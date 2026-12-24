package main

import (
	"encoding/json"
	"testing"
)

func TestCompileRuntimeKeepsTheTracingOfATracedDomainOnly(t *testing.T) {
	domain := func(name, extra string) json.RawMessage {
		return json.RawMessage(`{"schema_version":1,"domain":"` + name + `","revision":1,"pools":["shared-default"],` + extra + `"hostnames":[{"hostname":"www.` + name + `","origin":{"host":"o"}}]}`)
	}
	s := state{Sequence: 1, Domains: map[string]json.RawMessage{
		"1": domain("traced.test", `"tracing":{"sample_percent":5,"trust_visitor":false},`),
		"2": domain("plain.test", ""),
	}}
	_, pools, err := compileRuntime(s, nil)
	if err != nil {
		t.Fatal(err)
	}
	hosts := pools["shared-default"]["hosts"].(map[string]any)
	traced, _ := hosts["www.traced.test"].(map[string]any)["tracing"].(map[string]any)
	if traced["sample_percent"] != float64(5) || traced["trust_visitor"] != false {
		t.Fatalf("unexpected tracing %v", traced)
	}
	if _, present := hosts["www.plain.test"].(map[string]any)["tracing"]; present {
		t.Fatal("an untraced domain must carry no tracing")
	}
}
