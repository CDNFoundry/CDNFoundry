package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"reflect"
	"strings"
)

// A change log domain record is a domain snapshot without anything that belongs to one edge (its revision, the
// cells it is placed on, the country shown in the public headers) and without the shared objects it names (platform
// defaults, cache, compression and WAF profiles, certificates). rehydrateDomain puts those back, so the result is
// the snapshot the per-edge artifact carries and the same compile step produces the same host records from it.

const (
	kindDomain              = "domain"
	kindPlatformDefaults    = "platform_defaults"
	kindPool                = "pool"
	kindCacheProfile        = "cache_profile"
	kindCompressionProfile  = "compression_profile"
	kindWAFProfile          = "waf_profile"
	kindWAFRuleset          = "waf_ruleset"
	kindCertificate         = "certificate"
	maximumLogDomainRecords = 4 << 20
)

// logObjectResolver finds the latest held body of a shared object by kind and key.
type logObjectResolver interface {
	resolve(kind, key string) (digest string, body []byte, ok bool)
}

// domainPlacement is what the agent knows about one domain from its artifact: where it is placed on this host.
// An artifact carries it; a host that follows the log computes it from the placement objects instead.
type domainPlacement struct {
	Revision uint64
	Cells    []string
	Pop      string
}

func placementOf(raw json.RawMessage) (domainPlacement, error) {
	var artifact struct {
		Revision uint64   `json:"revision"`
		Cells    []string `json:"cells"`
		Settings struct {
			PublicHeaders struct {
				Pop string `json:"pop"`
			} `json:"public_headers"`
		} `json:"settings"`
	}
	if err := json.Unmarshal(raw, &artifact); err != nil {
		return domainPlacement{}, err
	}
	return domainPlacement{Revision: artifact.Revision, Cells: artifact.Cells, Pop: artifact.Settings.PublicHeaders.Pop}, nil
}

func decodeObject(body []byte) (map[string]any, error) {
	var decoded map[string]any
	if err := json.Unmarshal(body, &decoded); err != nil || decoded == nil {
		return nil, errors.New("object is not a JSON object")
	}
	return decoded, nil
}

func sharedObject(resolver logObjectResolver, kind, key string) (map[string]any, string, error) {
	digest, body, ok := resolver.resolve(kind, key)
	if !ok {
		return nil, "", fmt.Errorf("the %s %q is not held", kind, key)
	}
	object, err := decodeObject(body)
	if err != nil {
		return nil, "", fmt.Errorf("the %s %q: %w", kind, key, err)
	}
	return object, digest, nil
}

func asMap(value any) map[string]any {
	object, _ := value.(map[string]any)
	return object
}

func referenceKey(references map[string]any, kind string) (string, error) {
	key, _ := references[kind].(string)
	if key == "" {
		return "", fmt.Errorf("the domain record names no %s", kind)
	}
	return key, nil
}

// rehydrateDomain returns the artifact-equivalent snapshot of a domain record, and the digests of every shared
// object it used, in a fixed order, so the caller can tell when any of them changed.
func rehydrateDomain(record []byte, resolver logObjectResolver, placement domainPlacement) (map[string]any, []string, error) {
	domain, err := decodeObject(record)
	if err != nil {
		return nil, nil, err
	}
	references := asMap(domain["references"])
	if references == nil {
		return nil, nil, errors.New("the domain record names no shared objects")
	}
	delete(domain, "references")
	used := []string{}
	need := func(kind string) (map[string]any, error) {
		key, err := referenceKey(references, kind)
		if err != nil {
			return nil, err
		}
		object, digest, err := sharedObject(resolver, kind, key)
		if err != nil {
			return nil, err
		}
		used = append(used, digest)
		return object, nil
	}

	defaults, err := need(kindPlatformDefaults)
	if err != nil {
		return nil, nil, err
	}
	proxyDefaults, publicHeaders := asMap(defaults["proxy_defaults"]), asMap(defaults["public_headers"])
	if proxyDefaults == nil || publicHeaders == nil {
		return nil, nil, errors.New("the platform defaults are incomplete")
	}
	settings := asMap(domain["settings"])
	if settings == nil {
		return nil, nil, errors.New("the domain record has no settings")
	}
	compiled := map[string]any{}
	if inherits, _ := settings["inherits_defaults"].(bool); inherits {
		maps.Copy(compiled, proxyDefaults)
		compiled["maintenance"] = nil
		compiled["enabled"], compiled["diagnostics"] = settings["enabled"], settings["diagnostics"]
	} else {
		maps.Copy(compiled, settings)
	}
	choice, _ := compiled["diagnostics"].(string)
	if choice != "enabled" && choice != "disabled" {
		choice = "inherit"
	}
	headersEnabled, _ := publicHeaders["enabled"].(bool)
	diagnostics := false
	switch {
	case !headersEnabled:
	case choice == "enabled":
		diagnostics = true
	case choice == "disabled":
	default:
		diagnostics, _ = proxyDefaults["diagnostic_response_headers"].(bool)
	}
	prefix, _ := publicHeaders["prefix"].(string)
	compiled["diagnostics"] = choice
	compiled["diagnostic_headers"] = diagnostics
	// Both fields are there only when they say something, as CompileDomainSnapshot writes them.
	language, _ := compiled["page_language"].(string)
	localized := language == "country"
	if language != "country" && language != "english" {
		delete(compiled, "page_language")
		localized, _ = proxyDefaults["localized_error_pages"].(bool)
	}
	if localized {
		compiled["localized_pages"] = true
	}
	compiled["public_headers"] = map[string]any{"enabled": headersEnabled, "prefix": prefix, "pop": placement.Pop, "diagnostics": diagnostics}
	domain["settings"] = compiled

	if _, err := need(kindPool); err != nil && references[kindPool] != nil {
		return nil, nil, err
	}
	cacheProfile, err := need(kindCacheProfile)
	if err != nil {
		return nil, nil, err
	}
	cache := asMap(domain["cache"])
	if cache == nil {
		return nil, nil, errors.New("the domain record has no cache settings")
	}
	cache["profile_name"], cache["profile"] = cacheProfile["name"], cacheProfile["profile"]
	compressionProfile, err := need(kindCompressionProfile)
	if err != nil {
		return nil, nil, err
	}
	compression := asMap(domain["compression"])
	if compression == nil {
		return nil, nil, errors.New("the domain record has no compression settings")
	}
	compression["profile_name"] = compressionProfile["name"]

	wafProfile, err := need(kindWAFProfile)
	if err != nil {
		return nil, nil, err
	}
	ruleset, err := need(kindWAFRuleset)
	if err != nil {
		return nil, nil, err
	}
	waf := map[string]any{}
	maps.Copy(waf, wafProfile)
	maps.Copy(waf, asMap(domain["waf"]))
	waf["ruleset"] = ruleset["ruleset"]
	domain["waf"] = waf

	reference := asMap(domain["tls"])
	if reference == nil {
		return nil, nil, errors.New("the domain record has no TLS reference")
	}
	loadCertificate := func(id string) (map[string]any, error) {
		object, digest, err := sharedObject(resolver, kindCertificate, id)
		if err != nil {
			return nil, err
		}
		used = append(used, digest)
		return object, nil
	}
	tls := map[string]any{"mode": reference["mode"], "certificate": nil}
	if id, ok := reference["certificate"].(string); ok && id != "" {
		if tls["certificate"], err = loadCertificate(id); err != nil {
			return nil, nil, err
		}
	}
	certificates := []any{}
	ids, _ := reference["certificates"].([]any)
	for _, item := range ids {
		id, ok := item.(string)
		if !ok || id == "" {
			return nil, nil, errors.New("the domain record names a certificate that is not an identifier")
		}
		certificate, err := loadCertificate(id)
		if err != nil {
			return nil, nil, err
		}
		certificates = append(certificates, certificate)
	}
	tls["certificates"] = certificates
	domain["tls"] = tls

	cells := placement.Cells
	if cells == nil {
		cells = []string{}
	}
	domain["revision"], domain["cells"] = placement.Revision, cells
	return domain, used, nil
}

// referencedObjects lists the shared objects a domain record names, as kind and key, without resolving them.
func referencedObjects(record []byte) ([][2]string, error) {
	domain, err := decodeObject(record)
	if err != nil {
		return nil, err
	}
	references := asMap(domain["references"])
	if references == nil {
		return nil, errors.New("the domain record names no shared objects")
	}
	var out [][2]string
	for kind, key := range references {
		if text, ok := key.(string); ok && text != "" {
			out = append(out, [2]string{kind, text})
		}
	}
	reference := asMap(domain["tls"])
	if reference != nil {
		if id, ok := reference["certificate"].(string); ok && id != "" {
			out = append(out, [2]string{kindCertificate, id})
		}
		ids, _ := reference["certificates"].([]any)
		for _, item := range ids {
			if id, ok := item.(string); ok && id != "" {
				out = append(out, [2]string{kindCertificate, id})
			}
		}
	}
	return out, nil
}

// validateSharedObject applies the typed checks a shared object must pass before it is held.
func validateSharedObject(kind, key string, body []byte) error {
	object, err := decodeObject(body)
	if err != nil {
		return err
	}
	switch kind {
	case kindPlatformDefaults:
		headers := asMap(object["public_headers"])
		if asMap(object["proxy_defaults"]) == nil || headers == nil {
			return errors.New("platform defaults need proxy_defaults and public_headers")
		}
		if _, ok := headers["enabled"].(bool); !ok {
			return errors.New("platform defaults public_headers.enabled must be a boolean")
		}
		if _, ok := headers["prefix"].(string); !ok {
			return errors.New("platform defaults public_headers.prefix must be text")
		}
	case kindPool:
		if name, _ := object["name"].(string); name != key || !validPoolName(name) {
			return errors.New("a pool object must carry the name that keys it")
		}
		if replicas, present := object["replicas_per_edge"]; present {
			if count, ok := replicas.(float64); !ok || count < 1 || count > maximumReplicas || count != float64(int(count)) {
				return errors.New("a pool object needs between 1 and 32 cells per host")
			}
		}
	case kindCacheProfile:
		if name, _ := object["name"].(string); name != key || asMap(object["profile"]) == nil {
			return errors.New("a cache profile needs its name and a profile object")
		}
	case kindCompressionProfile:
		if name, _ := object["name"].(string); name != key || asMap(object["profile"]) == nil {
			return errors.New("a compression profile needs its name and a profile object")
		}
	case kindWAFProfile:
		if name, _ := object["name"].(string); name != key {
			return errors.New("a WAF profile must carry the name that keys it")
		}
	case kindWAFRuleset:
		if _, ok := object["ruleset"]; !ok || key != "managed" {
			return errors.New("the WAF rule set object needs a ruleset")
		}
	case kindPlacement:
		_, err := decodePlacement(key, body)
		return err
	case kindEdgeLocation:
		_, err := decodeEdgeLocation(key, body)
		return err
	case kindCertificate:
		if id, _ := object["id"].(string); id != key || object["certificate_pem"] == nil {
			return errors.New("a certificate object needs its identifier and certificate")
		}
		if _, leaked := object["private_key_pem"]; leaked {
			return errors.New("a certificate object must not carry a private key")
		}
	default:
		return errors.New("unknown object kind " + kind)
	}
	return nil
}

// validateDomainRecord rehydrates a record for a placeholder cell and compiles it with the strict checks the
// artifact path applies, so a record the cells could not serve is refused when it is applied, not later.
func validateDomainRecord(name string, record []byte, resolver logObjectResolver) error {
	if len(record) > maximumLogDomainRecords {
		return errors.New("the domain record is too large")
	}
	snapshot, _, err := rehydrateDomain(record, resolver, domainPlacement{Cells: []string{"cell-01"}})
	if err != nil {
		return err
	}
	if !strings.EqualFold(fmt.Sprint(snapshot["domain"]), name) {
		return errors.New("the domain record names a different domain than its key")
	}
	raw, err := json.Marshal(snapshot)
	if err != nil {
		return err
	}
	_, _, err = compileRuntime(state{Domains: map[string]json.RawMessage{"validate": raw}}, nil)
	return err
}

// canonicalEqual reports whether two JSON documents hold the same value, whatever their key order.
func canonicalEqual(left, right []byte) bool {
	var a, b any
	if json.Unmarshal(left, &a) != nil || json.Unmarshal(right, &b) != nil {
		return false
	}
	return reflect.DeepEqual(a, b)
}
