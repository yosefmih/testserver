package amc

import (
	"net/url"
	"testing"
)

func TestWaitingRoomExit(t *testing.T) {
	queuePage, err := url.Parse("https://queue.amctheatres.com/?c=amctheatres&e=globalsafetynetweb&enqueuetoken=abc")
	if err != nil {
		t.Fatal(err)
	}

	passThrough := fetchedPage{
		finalURL: queuePage,
		body:     `<script>if(cookieEnabled){ document.location.href = decodeURIComponent('%2F%3Fc%3Damctheatres%26e%3Dglobalsafetynetweb%26t%3Dhttps%253A%252F%252Fwww.amctheatres.com%252Fshowtimes%252F1%252Fseats'); }</script>`,
	}
	exit, found := passThrough.waitingRoomExit()
	if !found {
		t.Fatal("exit not found on the pass-through page")
	}
	want := "https://queue.amctheatres.com/?c=amctheatres&e=globalsafetynetweb&t=https%3A%2F%2Fwww.amctheatres.com%2Fshowtimes%2F1%2Fseats"
	if exit != want {
		t.Errorf("exit = %s, want %s", exit, want)
	}

	challenge := fetchedPage{finalURL: queuePage, body: `<html><body>Verify you are human</body></html>`}
	if _, found := challenge.waitingRoomExit(); found {
		t.Error("a page with no script redirect reported an exit")
	}
}
