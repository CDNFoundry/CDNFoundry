FROM postgres:18.6-alpine3.24@sha256:9ba53c7d41ea093baf5c1ba635ba5434c4f979880527d49bb7d9237d3193085b
RUN apk add --no-cache python3 \
 && python3 -m venv /opt/patroni \
 && /opt/patroni/bin/pip install --no-cache-dir patroni[etcd3]==4.1.6 psycopg==3.3.10 psycopg-binary==3.3.10
