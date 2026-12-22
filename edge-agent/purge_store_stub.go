//go:build !cgo

package main

func writePurges(string, uint64, purgeUpdate, int) (purgeState, error) {
	return purgeState{}, errStoreUnavailable
}

func prunePurges(string, uint64, string, int64, int) (string, int, error) {
	return "", 0, errStoreUnavailable
}

func readPurges(string, string, string) (purgeState, bool, purgeMark, purgeMark, error) {
	return purgeState{}, false, purgeMark{}, purgeMark{}, errStoreUnavailable
}
