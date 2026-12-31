package main

import (
	"os"
	"path/filepath"
	"sync/atomic"
	"syscall"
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
// last page it has used and never shrinks, so it is what counts against the map and against the volume that holds it.
// The volume is usually far smaller than the map, which is only address space.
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
	var volume syscall.Statfs_t
	if err := syscall.Statfs(c.storeDir, &volume); err == nil && volume.Blocks > 0 {
		status["volume_bytes"] = volume.Blocks * uint64(volume.Bsize)
	}
	return status
}
