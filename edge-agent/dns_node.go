package main

import (
	"context"
	mathrand "math/rand/v2"
	"time"
)

// A DNS-only host runs the agent for one thing: the node-local PowerDNS gets the transfer key and the
// catalog zone, and pulls the zones that changed. It runs no cell, gateway or probe, and it reports on an
// endpoint of its own because the control plane counts it as no PoP.

func (c *client) runDNSNode(ctx context.Context) {
	failures := 0
	var lastFailure string
	var lastFailureAt time.Time
	once := env("EDGE_ONCE", "false") == "true"
	for {
		touchLiveness(c.dir)
		if err := c.renewIdentityIfDue(time.Now()); err != nil {
			logger.Error("edge identity renewal failed", "event", "edge_identity_renewal_failed", "edge_id", c.id.EdgeID, "error_code", "edge_identity_renewal_failed", "error", err.Error())
		}
		err := c.syncDNSNode()
		if err != nil {
			failures++
			if err.Error() != lastFailure || time.Since(lastFailureAt) >= time.Minute {
				logger.Error("DNS node synchronization failed", "event", "dns_node_sync_failed", "edge_id", c.id.EdgeID, "error_code", "dns_node_sync_failed", "error", err.Error())
				lastFailure, lastFailureAt = err.Error(), time.Now()
			}
		} else {
			failures = 0
			if lastFailure != "" {
				logger.Info("DNS node synchronization recovered", "event", "dns_node_sync_recovered", "edge_id", c.id.EdgeID)
				lastFailure = ""
			}
		}
		if once {
			return
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(nextInterval(failures, mathrand.Float64)):
		}
	}
}

// syncDNSNode is one pass: follow the control nodes, pull what changed, and report it. A zone that cannot
// be pulled is part of the report, not a failure of the pass.
func (c *client) syncDNSNode() error {
	c.syncControlAddresses()
	c.syncIdentityAuthorities()
	report := c.syncDNS()
	var answer struct{}
	return c.request("POST", "/edge/v1/dns/heartbeat", map[string]any{"agent_version": version, "dns": report}, &answer, true)
}
