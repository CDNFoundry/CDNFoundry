package main

import (
	"errors"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
)

// hubCache keeps segments and objects on disk inside a byte bound. Everything in it is immutable and named by
// content or by range, so a file is either whole or absent and eviction can never make the cache wrong, only
// colder. The least recently used file goes first, except the pinned head segment.
type hubCache struct {
	dir      string
	maxBytes int64

	mu      sync.Mutex
	sizes   map[string]int64
	used    map[string]uint64
	total   int64
	clock   uint64
	pinned  string
	objects int
	files   int
}

func newHubCache(dir string, maxBytes int64) (*hubCache, error) {
	if maxBytes < 1<<20 {
		return nil, errors.New("the hub cache must hold at least 1 MiB")
	}
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return nil, err
	}
	cache := &hubCache{dir: dir, maxBytes: maxBytes, sizes: map[string]int64{}, used: map[string]uint64{}}
	type found struct {
		name string
		size int64
		time int64
	}
	var existing []found
	err := filepath.WalkDir(dir, func(path string, entry os.DirEntry, err error) error {
		if err != nil || entry.IsDir() {
			return err
		}
		relative, _ := filepath.Rel(dir, path)
		info, err := entry.Info()
		if err != nil {
			return nil
		}
		if strings.HasSuffix(relative, ".tmp") {
			_ = os.Remove(path)
			return nil
		}
		existing = append(existing, found{filepath.ToSlash(relative), info.Size(), info.ModTime().UnixNano()})
		return nil
	})
	if err != nil {
		return nil, err
	}
	// Files used longest ago start with the lowest clock value.
	sort.Slice(existing, func(i, j int) bool { return existing[i].time < existing[j].time })
	for _, file := range existing {
		cache.clock++
		cache.sizes[file.name], cache.used[file.name] = file.size, cache.clock
		cache.total += file.size
		cache.count(file.name, 1)
	}
	cache.mu.Lock()
	cache.evictLocked()
	cache.mu.Unlock()
	return cache, nil
}

func (h *hubCache) count(name string, delta int) {
	if strings.HasPrefix(name, "objects/") {
		h.objects += delta
	} else {
		h.files += delta
	}
}

func cacheName(name string) (string, error) {
	clean := filepath.ToSlash(filepath.Clean(name))
	if clean != name || strings.HasPrefix(clean, "/") || strings.Contains(clean, "..") ||
		(!strings.HasPrefix(clean, "segments/") && !strings.HasPrefix(clean, "objects/")) {
		return "", errors.New("invalid cache name")
	}
	return clean, nil
}

func (h *hubCache) get(name string) ([]byte, bool) {
	name, err := cacheName(name)
	if err != nil {
		return nil, false
	}
	h.mu.Lock()
	_, known := h.sizes[name]
	if known {
		h.clock++
		h.used[name] = h.clock
	}
	h.mu.Unlock()
	if !known {
		return nil, false
	}
	body, err := os.ReadFile(filepath.Join(h.dir, filepath.FromSlash(name)))
	if err != nil {
		h.forget(name)
		return nil, false
	}
	return body, true
}

// put stores one file and evicts the least recently used until the bound holds. A file larger than the whole
// bound is refused, because it could only be kept by evicting everything.
func (h *hubCache) put(name string, body []byte) error {
	name, err := cacheName(name)
	if err != nil {
		return err
	}
	if int64(len(body)) > h.maxBytes {
		return errors.New("file is larger than the hub cache")
	}
	path := filepath.Join(h.dir, filepath.FromSlash(name))
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return err
	}
	if err := replaceFile(path, body, 0o600); err != nil {
		return err
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	if previous, ok := h.sizes[name]; ok {
		h.total -= previous
		h.count(name, -1)
	}
	h.clock++
	h.sizes[name], h.used[name] = int64(len(body)), h.clock
	h.total += int64(len(body))
	h.count(name, 1)
	h.evictLocked()
	return nil
}

// pin protects one file (the newest segment) from eviction.
func (h *hubCache) pin(name string) {
	h.mu.Lock()
	h.pinned = name
	h.mu.Unlock()
}

func (h *hubCache) evictLocked() {
	for h.total > h.maxBytes {
		oldest, oldestUsed := "", ^uint64(0)
		for name, used := range h.used {
			if name != h.pinned && used < oldestUsed {
				oldest, oldestUsed = name, used
			}
		}
		if oldest == "" {
			return
		}
		_ = os.Remove(filepath.Join(h.dir, filepath.FromSlash(oldest)))
		h.total -= h.sizes[oldest]
		h.count(oldest, -1)
		delete(h.sizes, oldest)
		delete(h.used, oldest)
	}
}

func (h *hubCache) forget(name string) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if size, ok := h.sizes[name]; ok {
		h.total -= size
		h.count(name, -1)
		delete(h.sizes, name)
		delete(h.used, name)
	}
}

func (h *hubCache) stats() (bytes int64, segments, objects int) {
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.total, h.files, h.objects
}
