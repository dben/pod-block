package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	pluginv1 "github.com/Silo-Server/silo-plugin-sdk/pkg/pluginproto/silo/plugin/v1"
	sdkmanifest "github.com/Silo-Server/silo-plugin-sdk/pkg/pluginsdk/manifest"
	"google.golang.org/protobuf/types/known/structpb"
)

const key = "pb_right"

// fakePodblock answers as pod-block's API does, and keeps the last request body it got.
func fakePodblock(t *testing.T) (*httptest.Server, *map[string]any) {
	t.Helper()
	last := map[string]any{}
	mux := http.NewServeMux()
	answer := func(pattern string, status int, body string) {
		mux.HandleFunc(pattern, func(w http.ResponseWriter, r *http.Request) {
			if r.Header.Get("Authorization") != "Bearer "+key {
				w.WriteHeader(http.StatusUnauthorized)
				_, _ = io.WriteString(w, `{"error":"That API key isn't right."}`)
				return
			}
			_ = json.NewDecoder(r.Body).Decode(&last)
			last["query"] = r.URL.RawQuery
			w.WriteHeader(status)
			_, _ = io.WriteString(w, body)
		})
	}
	answer("GET /api/v1/status", 200, `{"app":"pod-block","api":1}`)
	answer("GET /api/v1/charts", 200, `{"charts":[{"key":"top","title":"Popular Podcasts"}]}`)
	answer("GET /api/v1/charts/top", 200, `{"key":"top","title":"Popular Podcasts","results":[{"apple_id":11,"name":"A Show","status":null}]}`)
	answer("GET /api/v1/search", 200, `{"results":[{"apple_id":11,"name":"A Show","episodes":null,"status":"added"}]}`)
	answer("GET /api/v1/podcasts", 200, `{"podcasts":[{"id":3,"apple_id":11,"name":"A Show","feed_url":"https://example.com/private-feed","status":"ready"}]}`)
	answer("POST /api/v1/podcasts", 201, `{"podcast":{"id":3,"apple_id":11,"name":"A Show","feed_url":"https://example.com/private-feed","status":"added"}}`)
	server := httptest.NewServer(mux)
	t.Cleanup(server.Close)
	return server, &last
}

func config(t *testing.T, values map[string]any) []*pluginv1.ConfigEntry {
	t.Helper()
	value, err := structpb.NewStruct(values)
	if err != nil {
		t.Fatal(err)
	}
	return []*pluginv1.ConfigEntry{{Key: "podblock", Value: value}}
}

// newPlugin is one where account 7 can see Podcasts and account 8 only Movies.
func newPlugin(t *testing.T, values map[string]any) *plugin {
	t.Helper()
	p := &plugin{librariesOf: func(_ context.Context, user string) ([]library, error) {
		switch user {
		case "", "7":
			return []library{{"Movies"}, {"Podcasts"}}, nil
		case "8":
			return []library{{"Movies"}}, nil
		}
		return nil, errors.New("down")
	}}
	if values != nil {
		if err := p.configure(t.Context(), config(t, values)); err != nil {
			t.Fatal(err)
		}
	}
	return p
}

func ask(t *testing.T, p *plugin, user, method, path string, query map[string]any, body string) (int, string) {
	t.Helper()
	q, err := structpb.NewStruct(query)
	if err != nil {
		t.Fatal(err)
	}
	resp, err := p.Handle(t.Context(), &pluginv1.HandleHTTPRequest{Method: method, Path: path, Query: q, Body: []byte(body),
		Headers: map[string]string{"X-Silo-User-Id": user, "X-Silo-User-Name": "dave", "X-Silo-Profile-Id": "p1",
			"X-Silo-Profile-Name": "Anna", "Content-Type": "application/json"}})
	if err != nil {
		t.Fatal(err)
	}
	return int(resp.GetStatusCode()), string(resp.GetBody())
}

func want(t *testing.T, status int, body string, wantStatus int, wantBody string) {
	t.Helper()
	if status != wantStatus || !strings.Contains(body, wantBody) {
		t.Fatalf("got %d %s, want %d with %q", status, body, wantStatus, wantBody)
	}
}

func TestManifestIsOneSiloTakes(t *testing.T) {
	m, err := sdkmanifest.Load(manifest)
	if err != nil {
		t.Fatal(err)
	}
	if err := sdkmanifest.Validate(m); err != nil {
		t.Fatal(err)
	}
}

func TestThePageOpensForThoseWithAPodcastLibrary(t *testing.T) {
	server, _ := fakePodblock(t)
	for _, tc := range []struct {
		libraries string
		seven     int
		eight     int
	}{
		{"", 200, 403},
		{"podcasts", 200, 403},
		{"Shows, movies", 200, 200},
		{"Shows", 403, 403},
		{"*", 200, 200},
	} {
		p := newPlugin(t, map[string]any{"url": server.URL, "key": key, "libraries": tc.libraries})
		for user, expected := range map[string]int{"7": tc.seven, "8": tc.eight} {
			status, body := ask(t, p, user, "GET", "/", nil, "")
			if status != expected {
				t.Errorf("libraries %q, account %s: got %d, want %d", tc.libraries, user, status, expected)
			}
			if open := strings.Contains(body, "page.js"); open != (expected == 200) {
				t.Errorf("libraries %q, account %s: the wrong page", tc.libraries, user)
			}
			status, _ = ask(t, p, user, "GET", "/api/charts", map[string]any{"person": "silo:" + user + ":p1"}, "")
			if status != expected {
				t.Errorf("libraries %q, account %s: the API answered %d, want %d", tc.libraries, user, status, expected)
			}
		}
	}
	p := newPlugin(t, map[string]any{"url": server.URL, "key": key})
	status, body := ask(t, p, "9", "GET", "/", nil, "") // Silo couldn't say
	want(t, status, body, 502, "Silo isn&#39;t answering")
}

func TestWhatThePageAsks(t *testing.T) {
	server, last := fakePodblock(t)
	p := newPlugin(t, map[string]any{"url": server.URL + "/", "key": " " + key, "country": "GB"})
	me := map[string]any{"person": "silo:7:p1"}

	status, body := ask(t, p, "7", "GET", "/", nil, "")
	want(t, status, body, 200, `data-person="silo:7:p1" data-country="gb"`)
	status, body = ask(t, p, "7", "GET", "/api/charts", me, "")
	want(t, status, body, 200, `"title":"Popular Podcasts"`)
	status, body = ask(t, p, "7", "GET", "/api/charts/top", me, "")
	want(t, status, body, 200, `"status":""`)
	status, body = ask(t, p, "7", "GET", "/api/search", map[string]any{"person": "silo:7:p1", "q": "a b"}, "")
	want(t, status, body, 200, `"status":"added"`)
	if (*last)["query"] != "country=gb&q=a+b" {
		t.Errorf("searched with %v", (*last)["query"])
	}

	status, body = ask(t, p, "7", "POST", "/api/requests", me, `{"apple_id":11}`)
	want(t, status, body, 200, `"apple_id":11`)
	by, _ := (*last)["requested_by"].(map[string]any)
	if by["id"] != "silo:7:p1" || by["name"] != "Anna (dave)" || (*last)["apple_id"] != 11.0 || (*last)["country"] != "gb" {
		t.Errorf("requested with %v", *last)
	}
	if strings.Contains(body, "private-feed") {
		t.Error("the page was given a feed's address")
	}
	status, body = ask(t, p, "7", "GET", "/api/requests", me, "")
	want(t, status, body, 200, `"name":"A Show"`)
	if strings.Contains(body, "private-feed") {
		t.Error("the page was given a feed's address")
	}
}

func TestWhatIsRefused(t *testing.T) {
	server, _ := fakePodblock(t)
	p := newPlugin(t, map[string]any{"url": server.URL, "key": key})
	me := map[string]any{"person": "silo:7:p1"}
	status, body := ask(t, p, "7", "GET", "/api/requests", map[string]any{"person": "silo:7:p2"}, "")
	want(t, status, body, 409, "Someone else")
	status, body = ask(t, p, "7", "POST", "/api/requests", me, `{"url":"http://localhost/"}`)
	want(t, status, body, 400, "couldn't be read")
	status, body = ask(t, p, "7", "GET", "/api/nope", me, "")
	want(t, status, body, 404, "Not found")
	status, body = ask(t, p, "7", "GET", "/files/../manifest.json", nil, "")
	want(t, status, body, 404, "Not found")
	status, body = ask(t, p, "", "GET", "/", nil, "")
	want(t, status, body, 401, "Sign in")

	resp, _ := p.Handle(t.Context(), &pluginv1.HandleHTTPRequest{Method: "POST", Path: "/api/requests", Body: []byte(`{"apple_id":11}`),
		Query:   &structpb.Struct{Fields: map[string]*structpb.Value{"person": structpb.NewStringValue("silo:7:p1")}},
		Headers: map[string]string{"X-Silo-User-Id": "7", "X-Silo-Profile-Id": "p1", "Content-Type": "text/plain"}})
	want(t, int(resp.GetStatusCode()), string(resp.GetBody()), 415, "Expected JSON")

	status, body = ask(t, newPlugin(t, nil), "7", "GET", "/", nil, "")
	want(t, status, body, 503, "set up yet")
	status, body = ask(t, newPlugin(t, map[string]any{"url": server.URL, "key": "wrong"}), "7", "GET", "/api/charts", me, "")
	want(t, status, body, 502, "isn't answering") // people aren't told about the key
}

func TestCheckConnection(t *testing.T) {
	server, _ := fakePodblock(t)
	other := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { _, _ = io.WriteString(w, "<html>") }))
	defer other.Close()
	moved := httptest.NewServer(http.RedirectHandler(server.URL, http.StatusMovedPermanently))
	defer moved.Close()
	for _, tc := range []struct {
		values map[string]any
		says   string // empty when it works
	}{
		{map[string]any{"url": server.URL, "key": key}, ""},
		{map[string]any{"url": server.URL, "key": "wrong"}, "didn't accept the API key"},
		{map[string]any{"url": "pod-block:8000", "key": key}, "should look like"},
		{map[string]any{"url": server.URL}, "Enter the API key"},
		{map[string]any{"url": server.URL, "key": key, "country": "usa"}, "two-letter code"},
		{map[string]any{"url": server.URL, "key": key, "libraries": "Shows"}, "no library called Shows"},
		{map[string]any{"url": other.URL, "key": key}, "not as pod-block does"},
		{map[string]any{"url": moved.URL, "key": key}, "redirects to"},
		{map[string]any{"url": "http://127.0.0.1:1", "key": key}, "Couldn't reach pod-block"},
	} {
		resp, err := newPlugin(t, nil).TestConfiguration(t.Context(), &pluginv1.TestConfigurationRequest{Config: config(t, tc.values)})
		if err != nil {
			t.Fatal(err)
		}
		if resp.GetOk() != (tc.says == "") || !strings.Contains(resp.GetMessage(), tc.says) {
			t.Errorf("%v: got %v %q, want %q", tc.values, resp.GetOk(), resp.GetMessage(), tc.says)
		}
	}
}
