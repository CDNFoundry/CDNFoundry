#!/bin/sh
# The clustered layout of the telemetry schema, derived from the single-server one. Run it with the ClickHouse client of
# the seed server (the one that already holds the data), inside its container.
#
# Layout: every table that holds telemetry is `cdnf.<name>_local` (a replicated MergeTree) on each server, and
# `cdnf.<name>` is a Distributed table over all shards, so every query and insert keeps its name. The materialized views
# read and write the local tables. A few small tables (served zones, assistant usage, the usage start marker, the list of
# applied migrations) are replicated to every server in full.
#
# Commands:
#   convert            turn the seed's tables into the clustered layout, keeping every row in place
#   sync NODE...       create on each node what the seed has and the node lacks (schema only; data replicates)
#   migrate            apply new migrations on one server of each shard, then sync the others
#   revert             turn the seed back into the single-server layout (one shard only)
#   drop-replica NAME  forget a removed server in Keeper (run on a server of the same shard)
#   status             replica health of this server, as one line of JSON
#   reset              drop the telemetry database of a server that is joining and is no member
#   wait               wait until this server holds every row its replicas announced
#   tier DAYS          move parts older than DAYS to the cold volume of tables that keep rows longer
#   untier             stop moving parts to the cold volume
#   recall             move this server's parts back from the cold volume
#
# CLICKHOUSE_NODES lists the cluster as "shard:host" pairs, the seed first. CLICKHOUSE_ZK_ROOT is the Keeper path of
# this cluster. Every step can be run again.
set -eu

password="${CLICKHOUSE_PASSWORD:?CLICKHOUSE_PASSWORD is required}"
user="${CLICKHOUSE_USER:-cdnf}"
seed="${CLICKHOUSE_SEED_HOST:-127.0.0.1}"
root="${CLICKHOUSE_ZK_ROOT:-/clickhouse/g1}"
directory="${MIGRATIONS_DIRECTORY:-/migrations}"
# Tables every server holds in full. cluster_views only exists while a conversion is under way.
global_tables="served_zones assistant_usage_daily edge_usage_hourly_start schema_migrations"
# DNS events carry no domain id when they arrive, so they are spread evenly and every shard answers for a domain.
random_tables="dns_events dns_hourly dns_daily dns_traffic_1m dns_top_names"

# $1 = host; the rest goes to the client. Standard input is closed: the client would read rows from it.
on() {
    on_host="$1"; shift
    clickhouse-client --host "$on_host" --user "$user" --password "$password" --database cdnf "$@" </dev/null
}
sql() { on_host="$1"; on "$on_host" --query "$2" --format TSVRaw; }
# A statement that may be long or hold quotes is passed on standard input.
run_sql() { printf '%s\n' "$2" | clickhouse-client --host "$1" --user "$user" --password "$password" --database cdnf --multiquery; }

is_global() { case " $global_tables cluster_views " in *" $1 "*) return 0 ;; *) return 1 ;; esac; }

# The names (without _local) of every sharded table the server has, converted or not.
sharded_tables() {
    sql "$1" "SELECT DISTINCT replaceRegexpOne(name, '_local\$', '') FROM system.tables WHERE database = 'cdnf' AND (engine LIKE '%MergeTree' OR engine = 'Null') ORDER BY 1" |
        while read -r name; do is_global "$name" || echo "$name"; done
}

engine_of() { sql "$1" "SELECT engine FROM system.tables WHERE database = 'cdnf' AND name = '$2'"; }
ddl_of() { sql "$1" "SELECT create_table_query FROM system.tables WHERE database = 'cdnf' AND name = '$2'"; }
views_of() { sql "$1" "SELECT name FROM system.tables WHERE database = 'cdnf' AND engine = 'MaterializedView' ORDER BY name"; }

# Rewrite every reference to a sharded table in a statement to its local table.
localise() {
    statement="$1"
    for table in $2; do
        statement="$(printf '%s' "$statement" | sed -E "s/cdnf\.${table}([^A-Za-z0-9_]|\$)/cdnf.${table}_local\1/g")"
    done
    printf '%s' "$statement"
}

sharding_key() {
    case " $random_tables " in *" $1 "*) echo 'rand()'; return ;; esac
    if [ "$(sql "$2" "SELECT count() FROM system.columns WHERE database = 'cdnf' AND table = '$1_local' AND name = 'domain_id'")" = 1 ]; then
        echo 'cityHash64(domain_id)'
    else
        echo 'rand()'
    fi
}

# Convert one server's own tables. Views are saved first, so an interrupted run recreates them.
convert() {
    host="$1"
    tables="$(sharded_tables "$host")"
    pending=""
    for table in $tables; do
        engine="$(engine_of "$host" "${table}_local")"
        case "$engine" in
            Replicated*|Null) [ -n "$(engine_of "$host" "$table")" ] || pending="$pending $table" ;;
            *) pending="$pending $table" ;;
        esac
    done
    run_sql "$host" "CREATE TABLE IF NOT EXISTS cdnf.cluster_views (name String, ddl String) ENGINE = MergeTree ORDER BY name"
    if [ -n "$pending" ]; then
        for view in $(views_of "$host"); do
            definition="$(ddl_of "$host" "$view")"
            reads=""
            for table in $pending; do
                if printf '%s' "$definition" | grep -qE "cdnf\.${table}([^A-Za-z0-9_]|\$)"; then reads=yes; fi
            done
            [ -n "$reads" ] || continue
            encoded="$(printf '%s' "$definition" | base64 | tr -d '\n')"
            run_sql "$host" "INSERT INTO cdnf.cluster_views SELECT '$view', base64Decode('$encoded') WHERE '$view' NOT IN (SELECT name FROM cdnf.cluster_views)"
            run_sql "$host" "DROP TABLE cdnf.$view SYNC"
        done
    fi
    for table in $pending; do
        local_engine="$(engine_of "$host" "${table}_local")"
        if [ -z "$local_engine" ]; then
            run_sql "$host" "RENAME TABLE cdnf.$table TO cdnf.${table}_local"
            local_engine="$(engine_of "$host" "${table}_local")"
        fi
        case "$local_engine" in
            Null|Replicated*) ;;
            *MergeTree)
                run_sql "$host" "DETACH TABLE cdnf.${table}_local"
                run_sql "$host" "ATTACH TABLE cdnf.${table}_local AS REPLICATED"
                run_sql "$host" "SYSTEM RESTORE REPLICA cdnf.${table}_local"
                ;;
        esac
        echo "converted $table"
    done
    for table in $global_tables; do
        case "$(engine_of "$host" "$table")" in
            ""|Replicated*) continue ;;
        esac
        definition="$(ddl_of "$host" "$table" | sed -E "s/^CREATE TABLE cdnf\.${table} /CREATE TABLE IF NOT EXISTS cdnf.${table}_new /; s#ENGINE = ([A-Za-z]+)MergeTree\(([^)]*)\)#ENGINE = Replicated\1MergeTree('${root}/tables/global/cdnf/${table}', '{replica}', \2)#; s#ENGINE = MergeTree#ENGINE = ReplicatedMergeTree('${root}/tables/global/cdnf/${table}', '{replica}')#")"
        run_sql "$host" "$definition"
        run_sql "$host" "INSERT INTO cdnf.${table}_new SELECT * FROM cdnf.$table"
        run_sql "$host" "EXCHANGE TABLES cdnf.$table AND cdnf.${table}_new"
        run_sql "$host" "DROP TABLE cdnf.${table}_new SYNC"
        echo "converted $table"
    done
    for table in $tables; do
        run_sql "$host" "CREATE TABLE IF NOT EXISTS cdnf.$table AS cdnf.${table}_local ENGINE = Distributed('cdnf', 'cdnf', '${table}_local', $(sharding_key "$table" "$host"))"
    done
    for view in $(sql "$host" "SELECT name FROM cdnf.cluster_views ORDER BY name"); do
        definition="$(sql "$host" "SELECT ddl FROM cdnf.cluster_views WHERE name = '$view' LIMIT 1")"
        if [ -z "$(engine_of "$host" "$view")" ]; then run_sql "$host" "$(localise "$definition" "$tables")"; fi
    done
    run_sql "$host" "DROP TABLE cdnf.cluster_views SYNC"
}

# Add the columns a table of the source has and the target's lacks. Replicated tables replicate their own ALTERs.
sync_columns() {
    source="$1"; target="$2"; table="$3"
    case "$(engine_of "$target" "$table")" in Replicated*) return 0 ;; esac
    existing="$(sql "$target" "SELECT name FROM system.columns WHERE database = 'cdnf' AND table = '$table'")"
    sql "$source" "SELECT name, concat(backQuote(name), ' ', type, if(default_kind = '', '', concat(' ', default_kind, ' ', default_expression))) FROM system.columns WHERE database = 'cdnf' AND table = '$table' ORDER BY position" |
        while IFS="$(printf '\t')" read -r column definition; do
            printf '%s\n' "$existing" | grep -qx "$column" || run_sql "$target" "ALTER TABLE cdnf.$table ADD COLUMN IF NOT EXISTS $definition"
        done
}

# Make one server's schema equal to the source's: global tables, the dictionary, local tables, Distributed tables, views.
# What the target lacks is created in one go; what it has gets the columns, or the view text, it is missing.
sync_node() {
    source="$1"; target="$2"
    clickhouse-client --host "$target" --user "$user" --password "$password" --query "CREATE DATABASE IF NOT EXISTS cdnf" </dev/null
    present="$(sql "$target" "SELECT name FROM system.tables WHERE database = 'cdnf'")"
    ordered="SELECT name, multiIf(has(splitByChar(' ', '$global_tables'), name), 1, engine = 'Dictionary', 2, endsWith(name, '_local'), 3, engine = 'Distributed', 4, engine = 'MaterializedView', 5, 6) AS step, engine FROM system.tables WHERE database = 'cdnf' AND name != 'cluster_views' AND step < 6 ORDER BY step, name"
    create=""
    for entry in $(sql "$source" "SELECT concat(name, ':', engine) FROM ($ordered)"); do
        table="${entry%%:*}"; engine="${entry#*:}"
        if ! printf '%s\n' "$present" | grep -qx "$table"; then
            create="$create'$table',"
        elif [ "$engine" = MaterializedView ]; then
            definition="$(ddl_of "$source" "$table")"
            if [ "$(ddl_of "$target" "$table")" != "$definition" ]; then
                run_sql "$target" "DROP TABLE cdnf.$table SYNC"
                run_sql "$target" "$definition"
                echo "$target replaced $table"
            fi
        else
            case "$engine" in Replicated*|Dictionary) ;; *) sync_columns "$source" "$target" "$table" ;; esac
        fi
    done
    [ -n "$create" ] || return 0
    # One statement per object, in dependency order; the raw format keeps quotes as they are.
    statements="$(sql "$source" "SELECT concat(create_table_query, ';') FROM system.tables WHERE database = 'cdnf' AND name IN (${create%,}) ORDER BY multiIf(has(splitByChar(' ', '$global_tables'), name), 1, engine = 'Dictionary', 2, endsWith(name, '_local'), 3, engine = 'Distributed', 4, 5), name")"
    run_sql "$target" "$statements"
    echo "$target created $(printf '%s\n' "$statements" | wc -l) objects"
}

# The first server listed for each shard.
leaders() {
    seen=""
    for node in ${CLICKHOUSE_NODES:?CLICKHOUSE_NODES is required}; do
        shard="${node%%:*}"
        case " $seen " in *" $shard "*) continue ;; esac
        seen="$seen $shard"
        echo "${node#*:}"
    done
}

wait_for_replicas() {
    for table in $(sql "$1" "SELECT table FROM system.replicas WHERE database = 'cdnf' ORDER BY table"); do
        run_sql "$1" "SYSTEM SYNC REPLICA cdnf.$table"
    done
}

migrate() {
    first="$seed"
    applied=0
    run_sql "$first" "CREATE TABLE IF NOT EXISTS cdnf.schema_migrations (name String, checksum FixedString(64), applied_at DateTime DEFAULT now()) ENGINE = ReplicatedMergeTree('${root}/tables/global/cdnf/schema_migrations', '{replica}') ORDER BY name"
    for file in $(ls "$directory"/*.sql | sort); do
        name="$(basename "$file")"
        checksum="$(sha256sum "$file" | cut -d' ' -f1)"
        recorded="$(sql "$first" "SELECT checksum FROM cdnf.schema_migrations WHERE name = '$name' LIMIT 1")"
        [ "$recorded" = "$checksum" ] && continue
        if [ -n "$recorded" ]; then
            echo "$name changed after it was applied; add a new migration instead of editing it." >&2
            exit 1
        fi
        for leader in $(leaders); do
            run_sql "$leader" "$(localise "$(cat "$file")" "$(sharded_tables "$leader")")"
            convert "$leader"
            for table in $(sharded_tables "$leader"); do sync_columns_local "$leader" "$table"; done
        done
        for node in $CLICKHOUSE_NODES; do
            [ "${node#*:}" = "$first" ] || sync_node "$first" "${node#*:}"
        done
        run_sql "$first" "INSERT INTO cdnf.schema_migrations (name, checksum) VALUES ('$name', '$checksum')"
        echo "applied $name"
        applied=$((applied + 1))
    done
    echo "clickhouse_migrations_applied=$applied"
}

# A migration alters the local table; its Distributed table needs the new columns too.
sync_columns_local() {
    host="$1"; table="$2"
    existing="$(sql "$host" "SELECT name FROM system.columns WHERE database = 'cdnf' AND table = '$table'")"
    sql "$host" "SELECT name, concat(backQuote(name), ' ', type, if(default_kind = '', '', concat(' ', default_kind, ' ', default_expression))) FROM system.columns WHERE database = 'cdnf' AND table = '${table}_local' ORDER BY position" |
        while IFS="$(printf '\t')" read -r column definition; do
            printf '%s\n' "$existing" | grep -qx "$column" || run_sql "$host" "ALTER TABLE cdnf.$table ADD COLUMN IF NOT EXISTS $definition"
        done
}

revert() {
    shards="$(sql "$seed" "SELECT uniqExact(shard_num) FROM system.clusters WHERE cluster = 'cdnf'")"
    if [ "$shards" -gt 1 ]; then
        echo "The cluster has $shards shards: rows on the other shards would be lost. A second shard is the point of no return." >&2
        exit 1
    fi
    tables="$(sharded_tables "$seed")"
    wait_for_replicas "$seed"
    run_sql "$seed" "CREATE TABLE IF NOT EXISTS cdnf.cluster_views (name String, ddl String) ENGINE = MergeTree ORDER BY name"
    for view in $(views_of "$seed"); do
        encoded="$(ddl_of "$seed" "$view" | tr -d '\n' | base64 | tr -d '\n')"
        run_sql "$seed" "INSERT INTO cdnf.cluster_views SELECT '$view', base64Decode('$encoded') WHERE '$view' NOT IN (SELECT name FROM cdnf.cluster_views)"
        run_sql "$seed" "DROP TABLE cdnf.$view SYNC"
    done
    for table in $tables; do
        [ -n "$(engine_of "$seed" "${table}_local")" ] || continue
        run_sql "$seed" "DROP TABLE IF EXISTS cdnf.$table SYNC"
        case "$(engine_of "$seed" "${table}_local")" in
            Replicated*)
                run_sql "$seed" "DETACH TABLE cdnf.${table}_local"
                run_sql "$seed" "ATTACH TABLE cdnf.${table}_local AS NOT REPLICATED"
                ;;
        esac
        run_sql "$seed" "RENAME TABLE cdnf.${table}_local TO cdnf.$table"
        echo "reverted $table"
    done
    for table in $global_tables; do
        case "$(engine_of "$seed" "$table")" in Replicated*) ;; *) continue ;; esac
        definition="$(ddl_of "$seed" "$table" | sed -E "s/^CREATE TABLE cdnf\.${table} /CREATE TABLE IF NOT EXISTS cdnf.${table}_new /; s#ENGINE = Replicated([A-Za-z]*)MergeTree\('[^']*', '[^']*'(, ([^)]*))?\)#ENGINE = \1MergeTree(\3)#")"
        run_sql "$seed" "$definition"
        run_sql "$seed" "INSERT INTO cdnf.${table}_new SELECT * FROM cdnf.$table"
        run_sql "$seed" "EXCHANGE TABLES cdnf.$table AND cdnf.${table}_new"
        run_sql "$seed" "DROP TABLE cdnf.${table}_new SYNC"
    done
    for view in $(sql "$seed" "SELECT name FROM cdnf.cluster_views ORDER BY name"); do
        definition="$(sql "$seed" "SELECT ddl FROM cdnf.cluster_views WHERE name = '$view' LIMIT 1")"
        for table in $tables; do
            definition="$(printf '%s' "$definition" | sed -E "s/cdnf\.${table}_local([^A-Za-z0-9_]|\$)/cdnf.${table}\1/g")"
        done
        if [ -z "$(engine_of "$seed" "$view")" ]; then run_sql "$seed" "$definition"; fi
    done
    run_sql "$seed" "DROP TABLE cdnf.cluster_views SYNC"
    echo "clickhouse_layout=single"
}

# The delete rule of a local table, as "expression|interval function|number"; empty when it has none.
delete_rule() {
    sql "$1" "SELECT engine_full FROM system.tables WHERE database = 'cdnf' AND name = '$2'" |
        sed -nE "s/.* TTL (.* TO VOLUME 'cold', )?([^,]+) \+ (toInterval(Hour|Day|Month|Year))\(([0-9]+)\)( SETTINGS .*)?$/\2|\3|\5/p"
}

# $1 = the age in days at which a part moves; empty removes the move. A table that deletes rows sooner is left alone.
tiering() {
    after="$1"
    for leader in $(leaders); do
        for table in $(sharded_tables "$leader"); do
            rule="$(delete_rule "$leader" "${table}_local")"
            [ -n "$rule" ] || continue
            expression="${rule%%|*}"; rest="${rule#*|}"; interval="${rest%%|*}"; number="${rest#*|}"
            case "$interval" in
                toIntervalYear) days=$((number * 365)) ;;
                toIntervalMonth) days=$((number * 30)) ;;
                toIntervalDay) days=$number ;;
                *) days=0 ;;
            esac
            keep="$expression + $interval($number) DELETE"
            if [ -z "$after" ]; then
                current="$(sql "$leader" "SELECT engine_full FROM system.tables WHERE database = 'cdnf' AND name = '${table}_local'")"
                case "$current" in *"TO VOLUME 'cold'"*) ;; *) continue ;; esac
                run_sql "$leader" "ALTER TABLE cdnf.${table}_local MODIFY TTL $keep SETTINGS materialize_ttl_after_modify = 0"
            else
                [ "$days" -gt "$after" ] || continue
                run_sql "$leader" "ALTER TABLE cdnf.${table}_local MODIFY TTL $expression + toIntervalDay($after) TO VOLUME 'cold', $keep"
            fi
            echo "$leader tiering ${table}: ${after:-off}"
        done
    done
}

recall() {
    sql "$seed" "SELECT table, name FROM system.parts WHERE database = 'cdnf' AND active AND disk_name = 'cold' ORDER BY table, name" |
        while IFS="$(printf '\t')" read -r table part; do
            run_sql "$seed" "ALTER TABLE cdnf.$table MOVE PART '$part' TO DISK 'default'"
        done
    echo "cold_parts=$(sql "$seed" "SELECT count() FROM system.parts WHERE database = 'cdnf' AND active AND disk_name = 'cold'")"
}

case "${1:-}" in
    convert) convert "$seed"; echo "clickhouse_layout=cluster" ;;
    sync)
        shift
        for node in "$@"; do
            sync_node "$seed" "$node"
            wait_for_replicas "$node"
        done
        ;;
    migrate) migrate ;;
    reset) clickhouse-client --host "$seed" --user "$user" --password "$password" --query "DROP DATABASE IF EXISTS cdnf SYNC" </dev/null ;;
    wait) wait_for_replicas "$seed" ;;
    tier) tiering "${2:?tier needs an age in days}" ;;
    untier) tiering "" ;;
    recall) recall ;;
    revert) revert ;;
    drop-replica)
        name="${2:?drop-replica needs a replica name}"
        run_sql "$seed" "SYSTEM DROP REPLICA '$name'"
        ;;
    status)
        # Tables of one shard and tables every server holds have different replica counts, so each is compared on its own.
        on "$seed" --query "SELECT count() AS tables, countIf(is_readonly) AS readonly, sum(queue_size) AS queue, countIf(active_replicas < total_replicas) AS incomplete FROM system.replicas WHERE database = 'cdnf'" --format JSONEachRow
        ;;
    *) echo "usage: cluster.sh convert|sync NODE...|migrate|revert|drop-replica NAME|status|reset|wait|tier DAYS|untier|recall" >&2; exit 2 ;;
esac
