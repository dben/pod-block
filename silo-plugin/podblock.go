package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"
)

// How much of an answer is read. Silo takes 4 MiB at most from a plugin.
const maxAnswer = 3 << 20

// podblock talks to pod-block's API (podblock/web/routes/api.py).
type podblock struct {
	base string
	key  string
	http *http.Client
}

// show is a podcast in Apple's directory. Status says how far pod-block has come with it, and is empty for
// one it doesn't have.
type show struct {
	AppleID  int64  `json:"apple_id"`
	Name     string `json:"name"`
	Author   string `json:"author"`
	ImageURL string `json:"image_url"`
	Genre    string `json:"genre,omitempty"`
	Episodes int    `json:"episodes"`
	Status   string `json:"status"`
}

// chart is one row of the page.
type chart struct {
	Key     string `json:"key"`
	Title   string `json:"title"`
	Results []show `json:"results,omitempty"`
}

// requester is who a request is noted under in pod-block.
type requester struct {
	ID   string `json:"id"`
	Name string `json:"name,omitempty"`
}

// refusal is an error pod-block answered with.
type refusal struct {
	status  int
	message string
}

func (r *refusal) Error() string { return r.message }

func newPodblock(address, key string) (*podblock, error) {
	address, key = strings.TrimRight(strings.TrimSpace(address), "/"), strings.TrimSpace(key)
	u, err := url.Parse(address)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" || u.User != nil ||
		u.RawQuery != "" || u.Fragment != "" {
		return nil, errors.New("The address should look like http://pod-block:8000")
	}
	if key == "" {
		return nil, errors.New("Enter the API key from pod-block's Account page")
	}
	return &podblock{base: address, key: key, http: &http.Client{
		Timeout: 60 * time.Second, // adding a podcast fetches its feed first
		// The key goes to the address the admin entered and nowhere else.
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}}, nil
}

// call sends a request and decodes pod-block's answer into out. An error pod-block answered with is a *refusal.
func (p *podblock) call(ctx context.Context, method, path string, query url.Values, in, out any) error {
	var body io.Reader
	if in != nil {
		data, err := json.Marshal(in)
		if err != nil {
			return err
		}
		body = bytes.NewReader(data)
	}
	address := p.base + "/api/v1" + path
	if len(query) > 0 {
		address += "?" + query.Encode()
	}
	req, err := http.NewRequestWithContext(ctx, method, address, body)
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "Bearer "+p.key)
	req.Header.Set("Accept", "application/json")
	if in != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := p.http.Do(req)
	if err != nil {
		if urlErr, ok := errors.AsType[*url.Error](err); ok {
			err = urlErr.Err // without the address, which can hold what someone searched for
		}
		return fmt.Errorf("Couldn't reach pod-block: %w", err)
	}
	defer resp.Body.Close()
	data, err := io.ReadAll(io.LimitReader(resp.Body, maxAnswer))
	if err != nil {
		return fmt.Errorf("Couldn't read pod-block's answer: %w", err)
	}
	switch {
	case resp.StatusCode >= 300 && resp.StatusCode < 400:
		return fmt.Errorf("That address redirects to %s. Enter the final one", resp.Header.Get("Location"))
	case resp.StatusCode == http.StatusUnauthorized:
		return &refusal{http.StatusUnauthorized, "pod-block didn't accept the API key"}
	case resp.StatusCode >= 400:
		var answer struct{ Error string }
		if json.Unmarshal(data, &answer) != nil || answer.Error == "" {
			return fmt.Errorf("pod-block answered %d. It may need an update", resp.StatusCode)
		}
		return &refusal{resp.StatusCode, answer.Error}
	}
	if err := json.Unmarshal(data, out); err != nil {
		return errors.New("That address answered, but not as pod-block does")
	}
	return nil
}

// check reports whether the address and key work.
func (p *podblock) check(ctx context.Context) error {
	var answer struct{ App string }
	if err := p.call(ctx, http.MethodGet, "/status", nil, nil, &answer); err != nil {
		return err
	}
	if answer.App != "pod-block" {
		return errors.New("That address answered, but not as pod-block does")
	}
	return nil
}

func (p *podblock) charts(ctx context.Context) ([]chart, error) {
	var answer struct{ Charts []chart }
	err := p.call(ctx, http.MethodGet, "/charts", nil, nil, &answer)
	return answer.Charts, err
}

func (p *podblock) chart(ctx context.Context, key, country string) (*chart, error) {
	var answer chart
	err := p.call(ctx, http.MethodGet, "/charts/"+url.PathEscape(key), url.Values{"country": {country}}, nil, &answer)
	return &answer, err
}

func (p *podblock) search(ctx context.Context, q, country string) ([]show, error) {
	var answer struct{ Results []show }
	err := p.call(ctx, http.MethodGet, "/search", url.Values{"q": {q}, "country": {country}}, nil, &answer)
	return answer.Results, err
}

func (p *podblock) requests(ctx context.Context, who requester) ([]show, error) {
	var answer struct{ Podcasts []show }
	err := p.call(ctx, http.MethodGet, "/podcasts", url.Values{"requester": {who.ID}}, nil, &answer)
	return answer.Podcasts, err
}

func (p *podblock) request(ctx context.Context, appleID int64, country string, who requester) (*show, error) {
	var answer struct{ Podcast show }
	err := p.call(ctx, http.MethodPost, "/podcasts", nil,
		map[string]any{"apple_id": appleID, "country": country, "requested_by": who}, &answer)
	return &answer.Podcast, err
}
