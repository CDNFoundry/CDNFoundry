//go:build !cgo

package main

const storeCgoAvailable = false

func applyRuntimeStore(string, uint64, storePlan) (string, int, error) {
	return "", 0, errStoreUnavailable
}

func readRuntimeStoreHost(string, string, string) (map[string]any, error) {
	return nil, errStoreUnavailable
}
