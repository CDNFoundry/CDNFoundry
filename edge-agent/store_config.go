package main

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strconv"
)

// configureRuntimeStore turns the runtime store on when EDGE_RUNTIME_STORE is true. It is off by default: with it
// off, every cell runtime file is written whole exactly as before. Turning it off again takes effect at the next
// activation, which writes whole files again, so the switch can be rolled back without removing anything.
func (c *client) configureRuntimeStore() error {
	if env("EDGE_RUNTIME_STORE", "false") != "true" {
		return nil
	}
	if !storeCgoAvailable {
		return errStoreUnavailable
	}
	c.storeDir = env("EDGE_STORE_DIR", "/var/lib/cdnfoundry/store")
	if !filepath.IsAbs(c.storeDir) {
		return errors.New("EDGE_STORE_DIR must be an absolute path")
	}
	if raw := env("EDGE_STORE_MAP_BYTES", ""); raw != "" {
		value, err := strconv.ParseUint(raw, 10, 64)
		if err != nil || value < 64<<20 {
			return errors.New("EDGE_STORE_MAP_BYTES must be a number of bytes, at least 64 MiB")
		}
		c.storeMapBytes = value
	}
	return nil
}

// runStoreBuild builds the store of one cell from a whole runtime file and writes the pointer file a cell reads
// beside it. It is the same code path an activation uses, and serves the qualification scripts, which have no
// agent. Each cell gets its own environment in a subdirectory of STORE_DIR, named in the pointer file, so building
// one cell never removes the records of another: edge-agent --store-build RUNTIME_FILE STORE_DIR CELL POINTER_FILE.
func runStoreBuild(runtimeFile, storeDir, cell, pointerFile string) error {
	body, err := os.ReadFile(runtimeFile)
	if err != nil {
		return err
	}
	var runtime map[string]any
	if err := json.Unmarshal(body, &runtime); err != nil {
		return err
	}
	sequence, _ := runtime["sequence"].(float64)
	identity, err := cellRuntimeIdentity(runtime, true)
	if err != nil {
		return err
	}
	plan, err := buildStorePlan([]storeCell{{Name: cell, Identity: identity, Sequence: uint64(sequence), Runtime: runtime}})
	if err != nil {
		return err
	}
	plan.AllowSequenceRegression = true
	storeID, _, err := applyRuntimeStore(filepath.Join(storeDir, cell), 0, plan)
	if err != nil {
		return err
	}
	pointer, err := json.Marshal(storeCellPointer(runtime, cell, identity, storeID, cell, uint64(sequence), plan.Meta[cell].HostCount))
	if err != nil {
		return err
	}
	if err := writeAtomic(pointerFile, pointer); err != nil {
		return err
	}
	return writeAtomic(runtimeStampPath(pointerFile), []byte(identity+"\n"))
}
