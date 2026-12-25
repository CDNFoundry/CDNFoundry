//go:build !cgo

package main

import (
	"errors"
	"time"
)

// Without cgo there is no runtime store, so the store cannot be filled from the change log.

type logApplyState struct{}

func isLogRejection(error) bool { return false }

func (c *client) configureLogApply() error {
	if env("EDGE_STORE_FROM_CHANGE_LOG", "false") == "true" {
		return errStoreUnavailable
	}
	return nil
}
func (c *client) logApplyEnabled() bool              { return false }
func (c *client) logServedSequence() uint64          { return 0 }
func (c *client) logAppliedPosition() chainPosition  { return chainPosition{} }
func (c *client) logAppliedSequence() (uint64, bool) { return 0, false }
func (c *client) applyLogSegment(relaySource, verifiedSegment) error {
	return errors.New("unavailable")
}
func (c *client) loadLogSnapshot(relaySource, verifiedSnapshot) error {
	return errors.New("unavailable")
}
func (c *client) logApplyBackoff(time.Time) bool { return false }
func (c *client) noteLogRejection(time.Time)     {}
func (c *client) effectiveState(s state) state   { return s }
func (c *client) refreshFromLog()                {}
func (c *client) noteLogHead(uint64)             {}
func (c *client) afterActivation()               {}
func (c *client) logStatus() map[string]any      { return nil }
