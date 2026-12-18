package main

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestHubCacheStaysWithinItsBoundAndEvictsTheLeastRecentlyUsed(t *testing.T) {
	cache, err := newHubCache(t.TempDir(), 1<<20)
	if err != nil {
		t.Fatal(err)
	}
	block := []byte(strings.Repeat("x", 300<<10))
	for _, name := range []string{"objects/aa/one", "objects/aa/two", "objects/aa/three"} {
		if err := cache.put(name, block); err != nil {
			t.Fatal(err)
		}
	}
	if _, ok := cache.get("objects/aa/one"); !ok {
		t.Fatal("three blocks fit in the bound")
	}
	if err := cache.put("objects/aa/four", block); err != nil {
		t.Fatal(err)
	}
	if bytes, _, _ := cache.stats(); bytes > 1<<20 {
		t.Fatalf("the bound is %d, the cache holds %d", 1<<20, bytes)
	}
	if _, ok := cache.get("objects/aa/two"); ok {
		t.Fatal("the least recently used file must go first")
	}
	if _, ok := cache.get("objects/aa/one"); !ok {
		t.Fatal("a file used recently must stay")
	}
}

func TestHubCacheNeverEvictsThePinnedHeadSegment(t *testing.T) {
	cache, _ := newHubCache(t.TempDir(), 1<<20)
	block := []byte(strings.Repeat("x", 400<<10))
	_ = cache.put("segments/head", block)
	cache.pin("segments/head")
	for i := 0; i < 6; i++ {
		_ = cache.put(fmt.Sprintf("objects/aa/%d", i), block)
	}
	if _, ok := cache.get("segments/head"); !ok {
		t.Fatal("the head segment is pinned")
	}
}

func TestHubCacheRefusesAFileLargerThanTheBoundAndUnsafeNames(t *testing.T) {
	cache, _ := newHubCache(t.TempDir(), 1<<20)
	if err := cache.put("objects/aa/big", make([]byte, 2<<20)); err == nil {
		t.Fatal("a file larger than the cache must be refused")
	}
	for _, name := range []string{"../escape", "/abs", "objects/../../x", "other/x"} {
		if err := cache.put(name, []byte("x")); err == nil {
			t.Fatalf("%q must be refused", name)
		}
	}
}

func TestHubCacheIsRebuiltFromDiskAndHonoursALowerBoundAfterARestart(t *testing.T) {
	dir := t.TempDir()
	cache, _ := newHubCache(dir, 4<<20)
	block := []byte(strings.Repeat("x", 500<<10))
	for i := 0; i < 6; i++ {
		_ = cache.put(fmt.Sprintf("objects/aa/%d", i), block)
	}
	_ = os.WriteFile(filepath.Join(dir, "objects", "aa", "partial.tmp"), []byte("half"), 0o600)

	smaller, err := newHubCache(dir, 1<<20)
	if err != nil {
		t.Fatal(err)
	}
	if bytes, _, objects := smaller.stats(); bytes > 1<<20 || objects == 0 {
		t.Fatalf("expected a bounded, non-empty cache, got %d bytes %d objects", bytes, objects)
	}
	if _, err := os.Stat(filepath.Join(dir, "objects", "aa", "partial.tmp")); err == nil {
		t.Fatal("an interrupted write must be removed")
	}
	if _, err := newHubCache(t.TempDir(), 1000); err == nil {
		t.Fatal("a cache below 1 MiB is refused")
	}
}
