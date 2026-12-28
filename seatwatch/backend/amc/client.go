package amc

import (
	"context"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/http/cookiejar"
	"net/url"
	"regexp"
	"strconv"
	"sync"
	"time"

	"go.opentelemetry.io/contrib/instrumentation/net/http/otelhttp"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
)

var tracer = otel.Tracer("seatwatch/amc")

const DefaultTheatrePath = "/movie-theatres/new-york-city/amc-lincoln-square-13"

const (
	waitingRoomHost    = "queue.amctheatres.com"
	maxWaitingRoomHops = 3
)

// Cloudflare answers 403 to a request that carries little more than a
// User-Agent, and lets through one shaped like a browser's page navigation.
var browserNavigationHeaders = map[string]string{
	"User-Agent":                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36",
	"Accept":                    "text/html,application/xhtml+xml,application/xml;q=0.9,image/jxl,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
	"Accept-Language":           "en-US,en;q=0.9",
	"Sec-Ch-Ua":                 `"Google Chrome";v="159", "Not/A)Brand";v="8", "Chromium";v="159"`,
	"Sec-Ch-Ua-Mobile":          "?0",
	"Sec-Ch-Ua-Platform":        `"macOS"`,
	"Sec-Fetch-Dest":            "document",
	"Sec-Fetch-Mode":            "navigate",
	"Sec-Fetch-Site":            "none",
	"Sec-Fetch-User":            "?1",
	"Upgrade-Insecure-Requests": "1",
	"Priority":                  "u=0, i",
}

// The waiting room's pass-through page does nothing but send the browser on
// to a URL embedded in its script.
var waitingRoomExitRe = regexp.MustCompile(`document\.location\.href = decodeURIComponent\('([^']+)'\)`)

// Client fetches amctheatres.com pages politely: requests are globally spaced
// by minInterval regardless of caller concurrency, and 429 responses are
// retried with backoff.
type Client struct {
	httpClient  *http.Client
	baseURL     string
	theatrePath string
	minInterval time.Duration

	mu     sync.Mutex
	nextAt time.Time

	waitingRoomMu sync.Mutex
}

// NewClient returns a client for one theatre. A non-empty egressInterface
// sends every AMC request out through that network interface, whatever the
// default route is.
func NewClient(theatrePath string, minInterval time.Duration, egressInterface string) (*Client, error) {
	transport := http.DefaultTransport.(*http.Transport).Clone()
	if egressInterface != "" {
		dialContext, err := interfaceBoundDialContext(egressInterface)
		if err != nil {
			return nil, fmt.Errorf("binding AMC requests to interface %s: %w", egressInterface, err)
		}
		transport.DialContext = dialContext
		transport.Proxy = nil
	}
	// The site sits behind Cloudflare bot management, which issues session
	// cookies (__cf_bm), and a waiting room whose pass is a cookie too.
	// Without a jar every request looks like a fresh anonymous session: it
	// gets rate-limited almost immediately and queues again each time.
	jar, _ := cookiejar.New(nil)
	return &Client{
		httpClient:  &http.Client{Timeout: 30 * time.Second, Jar: jar, Transport: otelhttp.NewTransport(transport)},
		baseURL:     "https://www.amctheatres.com",
		theatrePath: theatrePath,
		minInterval: minInterval,
	}, nil
}

func (c *Client) Showtimes(ctx context.Context, date time.Time) ([]Showtime, error) {
	ctx, span := tracer.Start(ctx, "amc.Showtimes")
	defer span.End()
	span.SetAttributes(attribute.String("date", date.Format("2006-01-02")))

	url := fmt.Sprintf("%s%s/showtimes?date=%s", c.baseURL, c.theatrePath, date.Format("2006-01-02"))
	html, err := c.get(ctx, url)
	if err != nil {
		return nil, err
	}
	showtimes, err := parseShowtimesTraced(ctx, html)
	if err == nil {
		span.SetAttributes(attribute.Int("showtimes_parsed", len(showtimes)))
	}
	return showtimes, err
}

func (c *Client) SeatingLayout(ctx context.Context, showtimeID int64) (SeatingLayout, error) {
	ctx, span := tracer.Start(ctx, "amc.SeatingLayout")
	defer span.End()
	span.SetAttributes(attribute.Int64("showtime_id", showtimeID))

	url := fmt.Sprintf("%s/showtimes/%d/seats", c.baseURL, showtimeID)
	html, err := c.get(ctx, url)
	if err != nil {
		return SeatingLayout{}, err
	}
	return parseSeatingLayoutTraced(ctx, html)
}

func parseShowtimesTraced(ctx context.Context, html string) ([]Showtime, error) {
	_, span := tracer.Start(ctx, "ParseShowtimes")
	defer span.End()
	span.SetAttributes(attribute.Int("html_bytes", len(html)))
	return ParseShowtimes(html)
}

func parseSeatingLayoutTraced(ctx context.Context, html string) (SeatingLayout, error) {
	_, span := tracer.Start(ctx, "ParseSeatingLayout")
	defer span.End()
	span.SetAttributes(attribute.Int("html_bytes", len(html)))
	layout, err := ParseSeatingLayout(html)
	if err == nil {
		span.SetAttributes(attribute.Int("seats_parsed", len(layout.Seats)))
	}
	return layout, err
}

func (c *Client) get(ctx context.Context, pageURL string) (string, error) {
	backoffs := []time.Duration{3 * time.Second, 8 * time.Second, 20 * time.Second}
	const maxRetryAfter = 30 * time.Second
	for attempt := 0; ; attempt++ {
		body, retryAfter, err := c.doGet(ctx, pageURL)
		if err == nil {
			return body, nil
		}
		if retryAfter == 0 || attempt >= len(backoffs) {
			return "", err
		}
		delay := backoffs[attempt]
		if retryAfter > delay {
			delay = min(retryAfter, maxRetryAfter)
		}
		log.Printf("amc: throttled (attempt %d, retrying in %s): %s", attempt+1, delay, pageURL)
		select {
		case <-ctx.Done():
			return "", ctx.Err()
		case <-time.After(delay):
		}
	}
}

// doGet fetches one page, passing through the waiting room when AMC sends the
// request there. On 429 it returns a non-zero retryAfter hint.
func (c *Client) doGet(ctx context.Context, pageURL string) (string, time.Duration, error) {
	landed, retryAfter, err := c.fetch(ctx, pageURL, "")
	if err != nil {
		return "", retryAfter, err
	}
	if !landed.inWaitingRoom() {
		return landed.body, 0, nil
	}
	return c.passWaitingRoom(ctx, pageURL)
}

// passWaitingRoom gets a page that AMC's Queue-it waiting room is holding
// back. With nobody queued, the room answers with a page whose script only
// sends the browser on to an embedded URL; following it leads back to the
// requested page and sets the cookie that lets later requests straight in.
// One caller passes at a time, so concurrent callers reuse that cookie
// instead of each queueing.
func (c *Client) passWaitingRoom(ctx context.Context, pageURL string) (string, time.Duration, error) {
	ctx, span := tracer.Start(ctx, "pass-waiting-room")
	defer span.End()
	c.waitingRoomMu.Lock()
	defer c.waitingRoomMu.Unlock()

	landed, retryAfter, err := c.fetch(ctx, pageURL, "")
	for hop := 0; err == nil && landed.inWaitingRoom(); hop++ {
		exit, found := landed.waitingRoomExit()
		if !found || hop == maxWaitingRoomHops {
			return "", 0, fmt.Errorf("GET %s: held in AMC's waiting room at %s", pageURL, landed.finalURL.Path)
		}
		log.Printf("amc: passing the waiting room for %s", pageURL)
		landed, retryAfter, err = c.fetch(ctx, exit, landed.finalURL.String())
	}
	if err != nil {
		return "", retryAfter, err
	}
	return landed.body, 0, nil
}

type fetchedPage struct {
	finalURL *url.URL
	body     string
}

func (p fetchedPage) inWaitingRoom() bool {
	return p.finalURL.Host == waitingRoomHost
}

func (p fetchedPage) waitingRoomExit() (string, bool) {
	match := waitingRoomExitRe.FindStringSubmatch(p.body)
	if match == nil {
		return "", false
	}
	relative, err := url.QueryUnescape(match[1])
	if err != nil {
		return "", false
	}
	exit, err := p.finalURL.Parse(relative)
	if err != nil {
		return "", false
	}
	return exit.String(), true
}

// fetch performs one rate-limited request, following redirects, and reports
// where it landed.
func (c *Client) fetch(ctx context.Context, target, referer string) (fetchedPage, time.Duration, error) {
	if err := c.waitTurn(ctx); err != nil {
		return fetchedPage{}, 0, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, target, nil)
	if err != nil {
		return fetchedPage{}, 0, err
	}
	for name, value := range browserNavigationHeaders {
		req.Header.Set(name, value)
	}
	if referer != "" {
		req.Header.Set("Referer", referer)
	}

	resp, err := c.httpClient.Do(req)
	if err != nil {
		return fetchedPage{}, 0, err
	}
	defer resp.Body.Close()
	if resp.StatusCode == http.StatusTooManyRequests {
		retryAfter := time.Second
		if s, err := strconv.Atoi(resp.Header.Get("Retry-After")); err == nil && s > 0 {
			retryAfter = time.Duration(s) * time.Second
		}
		return fetchedPage{}, retryAfter, fmt.Errorf("GET %s: status 429", target)
	}
	if resp.StatusCode != http.StatusOK {
		return fetchedPage{}, 0, fmt.Errorf("GET %s: status %d", target, resp.StatusCode)
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, 20<<20))
	if err != nil {
		return fetchedPage{}, 0, err
	}
	return fetchedPage{finalURL: resp.Request.URL, body: string(body)}, 0, nil
}

func (c *Client) waitTurn(ctx context.Context) error {
	c.mu.Lock()
	now := time.Now()
	if c.nextAt.Before(now) {
		c.nextAt = now
	}
	wait := c.nextAt.Sub(now)
	c.nextAt = c.nextAt.Add(c.minInterval)
	c.mu.Unlock()

	if wait <= 0 {
		return nil
	}
	_, span := tracer.Start(ctx, "rate-limit-wait")
	defer span.End()
	span.SetAttributes(attribute.Int64("wait_ms", wait.Milliseconds()))
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-time.After(wait):
		return nil
	}
}
