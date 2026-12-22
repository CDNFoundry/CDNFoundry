// Command packet-filter attaches the XDP packet filter to a host's public interfaces and reports what it does.
//
//	packet-filter run        attach, and stay attached while running
//	packet-filter status     the running filter's state as JSON
//	packet-filter confirm    keep the filter: without it, a filter that needs confirmation detaches again
//	packet-filter unconfirm  require a confirmation again, within a new window
//	packet-filter health     succeeds while the loader is alive and reporting
package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"
	"time"
)

const (
	reportEvery = 5 * time.Second
	retryEvery  = time.Minute
	staleAfter  = time.Minute
)

func routeInterfaces() []string {
	var names []string
	for _, table := range []struct {
		path string
		ipv6 bool
	}{{"/proc/net/route", false}, {"/proc/net/ipv6_route", true}} {
		file, err := os.Open(table.path)
		if err != nil {
			continue
		}
		for _, name := range defaultRouteInterfaces(file, table.ipv6) {
			if len(names) < maxInterfaces && !contains(names, name) {
				names = append(names, name)
			}
		}
		file.Close()
	}
	return names
}

func contains(list []string, value string) bool {
	for _, item := range list {
		if item == value {
			return true
		}
	}
	return false
}

func confirmed(cfg config) bool {
	_, err := os.Stat(filepath.Join(cfg.StateDir, "confirmed"))
	return err == nil
}

// start loads and attaches. On any failure the host is left without a filter and the reason says why.
func start(cfg config) (*filter, []attachment, error) {
	names := cfg.Interfaces
	if len(names) == 0 {
		names = routeInterfaces()
	}
	if len(names) == 0 {
		return nil, nil, errors.New("no interface carries a default route")
	}
	f, err := load(cfg)
	if err != nil {
		return nil, nil, err
	}
	attached, err := f.attach(names)
	if err != nil {
		f.close()
		return nil, nil, err
	}
	return f, attached, nil
}

func run(ctx context.Context, cfg config, cfgErr error) error {
	var (
		f        *filter
		current  status
		tried    time.Time
		deadline time.Time
		expired  bool
	)
	// A status left by an earlier loader must never be read as this one's.
	if err := os.Remove(filepath.Join(cfg.StateDir, "status.json")); err != nil && !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	ticker := time.NewTicker(reportEvery)
	defer ticker.Stop()
	defer func() {
		if f != nil {
			f.close()
		}
		current.Attached, current.Interfaces, current.Reason, current.Updated = false, nil, "stopped", time.Now().UTC()
		_ = publish(cfg, current)
	}()
	for {
		now := time.Now()
		switch {
		case cfgErr != nil:
			current.Reason = cfgErr.Error()
		case f == nil && !expired && now.Sub(tried) >= retryEvery:
			tried = now
			var attached []attachment
			var err error
			if f, attached, err = start(cfg); err != nil {
				current.Reason = err.Error()
				fmt.Fprintln(os.Stderr, "packet-filter: not attached:", err)
			} else {
				current.Attached, current.Interfaces, current.Reason = true, attached, ""
				deadline = now.Add(cfg.Confirm)
				fmt.Printf("packet-filter: attached to %v\n", attached)
			}
		}
		was := current.Confirmed
		current.Confirmed = confirmed(cfg)
		if was && !current.Confirmed {
			// A withdrawn confirmation opens a new window: the filter being changed keeps working meanwhile.
			deadline = now.Add(cfg.Confirm)
		}
		if f != nil {
			counted, err := f.packets()
			if err != nil {
				return err
			}
			current.Packets = counted
			if cfg.Confirm > 0 && !current.Confirmed && now.After(deadline) {
				f.close()
				f, expired = nil, true
				current.Attached, current.Interfaces = false, nil
				current.Reason = fmt.Sprintf("detached: not confirmed within %s of attaching", cfg.Confirm)
				fmt.Fprintln(os.Stderr, "packet-filter:", current.Reason)
			}
		}
		current.Updated = now.UTC()
		if err := publish(cfg, current); err != nil {
			return fmt.Errorf("write the status: %w", err) // exiting detaches: an unreported filter must not stay
		}
		select {
		case <-ctx.Done():
			return nil
		case <-ticker.C:
		}
	}
}

func command(name string) error {
	cfg, cfgErr := loadConfig()
	switch name {
	case "run":
		ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
		defer stop()
		return run(ctx, cfg, cfgErr)
	case "status", "health":
		s, err := readStatus(cfg)
		if err != nil {
			return err
		}
		if time.Since(s.Updated) > staleAfter {
			return errors.New("the loader stopped reporting")
		}
		if name == "status" {
			return json.NewEncoder(os.Stdout).Encode(s)
		}
		return nil // alive; a refused program is reported, not restarted over and over
	case "confirm":
		return replace(filepath.Join(cfg.StateDir, "confirmed"), time.Now().UTC().Format(time.RFC3339)+"\n")
	case "unconfirm":
		if err := os.Remove(filepath.Join(cfg.StateDir, "confirmed")); err != nil && !errors.Is(err, fs.ErrNotExist) {
			return err
		}
		return nil
	}
	return fmt.Errorf("unknown command %q: run, status, confirm, unconfirm or health", name)
}

func main() {
	name := "run"
	if len(os.Args) > 1 {
		name = os.Args[1]
	}
	if err := command(name); err != nil {
		fmt.Fprintln(os.Stderr, "packet-filter:", err)
		os.Exit(1)
	}
}
