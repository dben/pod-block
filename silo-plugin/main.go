// The Silo plugin for pod-block adds Podcast Requests to Silo: a page where people find podcasts and add them to
// pod-block. pod-block searches Apple's directory, adds the podcasts and remembers who asked for which.
package main

import (
	"bytes"
	"context"
	"embed"
	"encoding/json"
	"errors"
	"fmt"
	"html/template"
	"log"
	"mime"
	"net/http"
	"path"
	goruntime "runtime"
	"slices"
	"strconv"
	"strings"

	pluginv1 "github.com/Silo-Server/silo-plugin-sdk/pkg/pluginproto/silo/plugin/v1"
	"github.com/Silo-Server/silo-plugin-sdk/pkg/pluginsdk/httproute"
	"github.com/Silo-Server/silo-plugin-sdk/pkg/pluginsdk/runtime"
)

//go:embed manifest.json
var manifest []byte

//go:embed page
var page embed.FS

var pages = template.Must(template.ParseFS(page, "page/*.html"))

// The page's other files, each with its type.
var files = map[string]string{
	"page.css":                "text/css; charset=utf-8",
	"page.js":                 "text/javascript; charset=utf-8",
	"plus-jakarta-sans.woff2": "font/woff2",
}

// library is a Silo library, as far as this plugin needs to know it.
type library struct{ name string }

type plugin struct {
	pluginv1.UnimplementedHttpRoutesServer
	pluginv1.UnimplementedConfigurationChecksServer
	settings *settings // nil until they're filled in
	// librariesOf lists the libraries an account can see, or every one for "".
	librariesOf func(ctx context.Context, userID string) ([]library, error)
}

// settings is what the admin entered.
type settings struct {
	podblock  *podblock
	libraries []string // names; empty for any with "podcast" in it, "*" for everyone
	country   string
}

func main() {
	p := &plugin{librariesOf: siloLibraries}
	runtime.ServeManifestWithOptions(ownManifest(), "",
		runtime.CapabilityServers{HttpRoutes: p},
		runtime.WithConfigure(p.configure),
		runtime.WithConfigurationChecks(p))
}

// ownManifest is the manifest with only this build's platform, as build.sh puts it in the zip. Silo checks that
// the two are the same.
func ownManifest() []byte {
	var m map[string]any
	if err := json.Unmarshal(manifest, &m); err != nil {
		log.Fatal(err)
	}
	m["supported_platforms"] = []map[string]string{{"os": goruntime.GOOS, "arch": goruntime.GOARCH}}
	own, err := json.Marshal(m)
	if err != nil {
		log.Fatal(err)
	}
	return own
}

func siloLibraries(ctx context.Context, userID string) ([]library, error) {
	host := runtime.Host()
	if host == nil {
		return nil, errors.New("Silo isn't ready yet")
	}
	found, err := host.ListLibraries(ctx, userID)
	if err != nil {
		return nil, err
	}
	out := make([]library, 0, len(found))
	for _, l := range found {
		out = append(out, library{name: l.GetName()})
	}
	return out, nil
}

func readSettings(entries []*pluginv1.ConfigEntry) (*settings, error) {
	for _, entry := range entries {
		if entry.GetKey() != "podblock" {
			continue
		}
		fields := entry.GetValue().GetFields()
		client, err := newPodblock(fields["url"].GetStringValue(), fields["key"].GetStringValue())
		if err != nil {
			return nil, err
		}
		s := &settings{podblock: client, country: "us"}
		if country := strings.ToLower(strings.TrimSpace(fields["country"].GetStringValue())); country != "" {
			if len(country) != 2 || strings.Trim(country, "abcdefghijklmnopqrstuvwxyz") != "" {
				return nil, errors.New("The country should be a two-letter code, such as us or gb")
			}
			s.country = country
		}
		for name := range strings.SplitSeq(fields["libraries"].GetStringValue(), ",") {
			if name = strings.TrimSpace(name); name != "" {
				s.libraries = append(s.libraries, name)
			}
		}
		return s, nil
	}
	return nil, errors.New("Enter pod-block's address and API key")
}

// open reports whether the page opens for someone with these libraries. Silo doesn't tell plugins which hold
// podcasts, so it goes by their names.
func (s *settings) open(libraries []library) bool {
	return slices.Contains(s.libraries, "*") || slices.ContainsFunc(libraries, func(l library) bool {
		if len(s.libraries) == 0 {
			return strings.Contains(strings.ToLower(l.name), "podcast")
		}
		return slices.ContainsFunc(s.libraries, func(name string) bool {
			return strings.EqualFold(name, strings.TrimSpace(l.name))
		})
	})
}

// configure runs as the plugin starts. Silo starts it again when the settings change.
func (p *plugin) configure(_ context.Context, entries []*pluginv1.ConfigEntry) error {
	s, err := readSettings(entries)
	if err != nil {
		log.Printf("Not set up: %v", err)
		return nil // an error would keep the plugin from starting, and its page from saying so
	}
	p.settings = s
	return nil
}

// TestConfiguration is Check Connection on the settings page.
func (p *plugin) TestConfiguration(ctx context.Context, req *pluginv1.TestConfigurationRequest) (*pluginv1.TestConfigurationResponse, error) {
	s, err := readSettings(req.GetConfig())
	if err == nil {
		err = s.podblock.check(ctx)
	}
	if err == nil {
		err = p.checkLibraries(ctx, s)
	}
	if err != nil {
		return &pluginv1.TestConfigurationResponse{Message: err.Error() + "."}, nil
	}
	return &pluginv1.TestConfigurationResponse{Ok: true}, nil
}

// checkLibraries says so when the page would open for nobody.
func (p *plugin) checkLibraries(ctx context.Context, s *settings) error {
	all, err := p.librariesOf(ctx, "")
	if err != nil {
		log.Printf("Couldn't check the libraries: %v", err)
		return nil
	}
	if s.open(all) {
		return nil
	}
	names := make([]string, 0, len(all))
	for _, l := range all {
		names = append(names, l.name)
	}
	what := `No Silo library has "podcast" in its name`
	if len(s.libraries) > 0 {
		what = "Silo has no library called " + strings.Join(s.libraries, " or ")
	}
	return fmt.Errorf("pod-block is connected, but %s, so the page would open for nobody. Under Podcast libraries, "+
		"name one of these or enter *: %s", strings.ToLower(what[:1])+what[1:], strings.Join(names, ", "))
}

// Handle answers the page's requests. Silo has checked that someone is signed in, and says who.
func (p *plugin) Handle(ctx context.Context, req *pluginv1.HandleHTTPRequest) (*pluginv1.HandleHTTPResponse, error) {
	if name, ok := strings.CutPrefix(req.GetPath(), "/files/"); ok {
		return file(name), nil
	}
	viewer, ok := httproute.ViewerOf(req)
	if !ok {
		return problem(http.StatusUnauthorized, "Sign in to Silo first."), nil
	}
	who := requester{ID: fmt.Sprintf("silo:%d:%s", viewer.UserID, viewer.ProfileID), Name: displayName(viewer)}
	status, message := p.admit(ctx, viewer)
	if req.GetPath() == "/" {
		if message != "" {
			return html(status, "closed.html", message), nil
		}
		return html(http.StatusOK, "index.html", struct{ Person, Country string }{who.ID, p.settings.country}), nil
	}
	if message != "" {
		return problem(status, message), nil
	}
	// A browser's tabs share one Silo sign-in, so a page opened by one person could go on as the next.
	if query(req, "person") != who.ID {
		return problem(http.StatusConflict, "Someone else is using Silo in this browser now. Reload the page."), nil
	}
	answer, err := p.api(ctx, req, who)
	if err != nil {
		return failure(err, viewer.Admin), nil
	}
	return jsonAnswer(http.StatusOK, answer), nil
}

// admit decides whether the page opens for someone. If not, the message says why.
func (p *plugin) admit(ctx context.Context, viewer httproute.Viewer) (status int, message string) {
	if p.settings == nil {
		if viewer.Admin {
			return http.StatusServiceUnavailable, "Enter pod-block's address and API key in this plugin's settings."
		}
		return http.StatusServiceUnavailable, "Podcast requests aren't set up yet."
	}
	libraries, err := p.librariesOf(ctx, strconv.Itoa(viewer.UserID))
	if err != nil {
		log.Printf("Couldn't list someone's libraries: %v", err)
		return http.StatusBadGateway, "Silo isn't answering right now. Try again in a moment."
	}
	if p.settings.open(libraries) {
		return http.StatusOK, ""
	}
	if viewer.Admin {
		return http.StatusForbidden, "This page opens for people with a podcast library. Choose which in this plugin's settings, under Podcast libraries."
	}
	return http.StatusForbidden, "Your account doesn't have a podcast library."
}

// answers are what the page gets, always as an object.
type results struct {
	Results []show `json:"results"`
}

func (p *plugin) api(ctx context.Context, req *pluginv1.HandleHTTPRequest, who requester) (any, error) {
	pb, country := p.settings.podblock, p.settings.country
	key, one := strings.CutPrefix(req.GetPath(), "/api/charts/")
	switch route := req.GetMethod() + " " + req.GetPath(); {
	case route == "GET /api/charts":
		charts, err := pb.charts(ctx)
		return struct {
			Charts []chart `json:"charts"`
		}{charts}, err
	case req.GetMethod() == "GET" && one:
		return pb.chart(ctx, key, country)
	case route == "GET /api/search":
		found, err := pb.search(ctx, query(req, "q"), country)
		return results{found}, err
	case route == "GET /api/requests":
		found, err := pb.requests(ctx, who)
		return results{found}, err
	case route == "POST /api/requests":
		// Another site can't send JSON here without the browser asking Silo first.
		if kind, _, err := mime.ParseMediaType(httproute.Header(req, "Content-Type")); err != nil || kind != "application/json" {
			return nil, &refusal{http.StatusUnsupportedMediaType, "Expected JSON."}
		}
		var ask struct {
			AppleID int64 `json:"apple_id"`
		}
		if json.Unmarshal(req.GetBody(), &ask) != nil || ask.AppleID <= 0 {
			return nil, &refusal{http.StatusBadRequest, "That request couldn't be read."}
		}
		return pb.request(ctx, ask.AppleID, country, who)
	}
	return nil, &refusal{http.StatusNotFound, "Not found."}
}

// displayName is what pod-block shows. People name their own profiles, so it has the account's name too.
func displayName(viewer httproute.Viewer) string {
	profile, user := viewer.ProfileName, viewer.UserName
	if profile == "" || strings.EqualFold(profile, user) {
		return user
	}
	if user == "" {
		return profile
	}
	return profile + " (" + user + ")"
}

func query(req *pluginv1.HandleHTTPRequest, name string) string {
	return req.GetQuery().GetFields()[name].GetStringValue()
}

func file(name string) *pluginv1.HandleHTTPResponse {
	kind, ok := files[name]
	if !ok {
		return problem(http.StatusNotFound, "Not found.")
	}
	content, err := page.ReadFile(path.Join("page", name))
	if err != nil {
		return problem(http.StatusNotFound, "Not found.")
	}
	return respond(http.StatusOK, kind, "no-cache", content)
}

func html(status int, name string, data any) *pluginv1.HandleHTTPResponse {
	var out bytes.Buffer
	if err := pages.ExecuteTemplate(&out, name, data); err != nil {
		log.Printf("Couldn't make %s: %v", name, err)
		return problem(http.StatusInternalServerError, "Something went wrong.")
	}
	return respond(status, "text/html; charset=utf-8", "no-store", out.Bytes())
}

// failure is the page's answer to an error. What is wrong with the setup is for the log and the admin.
func failure(err error, admin bool) *pluginv1.HandleHTTPResponse {
	if no, ok := errors.AsType[*refusal](err); ok && no.status != http.StatusUnauthorized {
		return problem(no.status, no.message)
	}
	log.Print(err)
	if admin {
		return problem(http.StatusBadGateway, err.Error()+".")
	}
	return problem(http.StatusBadGateway, "pod-block isn't answering right now. Try again in a moment.")
}

func problem(status int, message string) *pluginv1.HandleHTTPResponse {
	return jsonAnswer(status, map[string]string{"error": message})
}

func jsonAnswer(status int, answer any) *pluginv1.HandleHTTPResponse {
	body, err := json.Marshal(answer)
	if err != nil {
		status, body = http.StatusInternalServerError, []byte(`{"error":"Something went wrong."}`)
	}
	return respond(status, "application/json", "no-store", body)
}

func respond(status int, contentType, cache string, body []byte) *pluginv1.HandleHTTPResponse {
	return &pluginv1.HandleHTTPResponse{
		StatusCode: int32(status),
		Headers:    map[string]string{"Content-Type": contentType, "Cache-Control": cache},
		Body:       body,
	}
}
