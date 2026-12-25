package main

import (
	"os"
	"path/filepath"
	"sync/atomic"
)

// The host's runtime store as the heartbeat reports it. Writes are counted since the agent started: an activation or a
// purge write that the store refused leaves the previous records in place, so nothing else shows that it failed.
var (
	storeWriteFailures   atomic.Uint64
	storeLastWriteFailed atomic.Bool
)

func noteStoreWrite(err error) {
	if err != nil {
		storeWriteFailures.Add(1)
	}
	storeLastWriteFailed.Store(err != nil)
}

// storeStatus is nil when the runtime store is off. data_bytes is the size of the data file, which LMDB grows to the
// last page it has used and never shrinks, so it is what counts against the map.
func (c *client) storeStatus() map[string]any {
	if c.storeDir == "" {
		return nil
	}
	mapBytes := c.storeMapBytes
	if mapBytes == 0 {
		mapBytes = storeDefaultMapBytes
	}
	status := map[string]any{"map_bytes": mapBytes, "write_failures": storeWriteFailures.Load(), "last_write_failed": storeLastWriteFailed.Load()}
	if info, err := os.Stat(filepath.Join(c.storeDir, "data.mdb")); err == nil {
		status["data_bytes"] = info.Size()
	}
	return status
}
