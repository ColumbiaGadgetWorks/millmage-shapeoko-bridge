package main

import (
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"
)

// fakeGSender plays gSender's HTTP API.
type fakeGSender struct {
	mu      sync.Mutex
	state   string
	reply   string // raw /api/controllers body, if set
	uploads []upload
}

type upload struct {
	port, visualizer, filename, body string
}

func (f *fakeGSender) start(t *testing.T) *httptest.Server {
	t.Helper()
	mux := http.NewServeMux()
	mux.HandleFunc("GET /api/controllers", func(w http.ResponseWriter, r *http.Request) {
		f.mu.Lock()
		defer f.mu.Unlock()
		if f.reply != "" {
			io.WriteString(w, f.reply)
			return
		}
		fmt.Fprintf(w, `[{"port":"/dev/ttyACM0","baudrate":115200,"workflow":{"state":%q}}]`, f.state)
	})
	mux.HandleFunc("POST /api/file", func(w http.ResponseWriter, r *http.Request) {
		if err := r.ParseMultipartForm(32 << 20); err != nil {
			http.Error(w, err.Error(), 400)
			return
		}
		file, hdr, err := r.FormFile("gcode")
		if err != nil {
			http.Error(w, "No file attached", 400)
			return
		}
		body, _ := io.ReadAll(file)
		f.mu.Lock()
		f.uploads = append(f.uploads, upload{r.FormValue("port"), r.FormValue("visualizer"), hdr.Filename, string(body)})
		f.mu.Unlock()
		io.WriteString(w, `{"msg":"Successfully loaded file"}`)
	})
	srv := httptest.NewServer(mux)
	t.Cleanup(srv.Close)
	return srv
}

func (f *fakeGSender) got() []upload {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]upload(nil), f.uploads...)
}

func TestGSenderSend(t *testing.T) {
	f := &fakeGSender{state: "idle"}
	srv := f.start(t)
	g := &GSender{URL: srv.URL + "/"}
	body := "G21\nG0 X1\nM30\n"
	if err := g.Send(`Plaque "décorée".nc`, []byte(body)); err != nil {
		t.Fatal(err)
	}
	up := f.got()
	want := upload{"/dev/ttyACM0", "VISUALIZER_PRIMARY", "Plaque _decoree_.nc", body}
	if len(up) != 1 || up[0] != want {
		t.Errorf("gSender received %+v, want %+v", up, want)
	}
}

func TestGSenderBusyRefuses(t *testing.T) {
	for _, state := range []string{"running", "paused"} {
		f := &fakeGSender{state: state}
		srv := f.start(t)
		err := (&GSender{URL: srv.URL}).Send("job.nc", []byte("G0 X1\n"))
		if !errors.Is(err, ErrNoRetry) || !strings.Contains(err.Error(), state) {
			t.Errorf("%s: err = %v, want a no-retry error naming the state", state, err)
		}
		if n := len(f.got()); n != 0 {
			t.Errorf("%s: %d uploads while busy", state, n)
		}
	}
}

func TestGSenderNoController(t *testing.T) {
	f := &fakeGSender{reply: `[]`}
	srv := f.start(t)
	if err := (&GSender{URL: srv.URL}).Send("job.nc", []byte("G0\n")); err != nil {
		t.Fatal(err)
	}
	if up := f.got(); len(up) != 1 || up[0].port != "" {
		t.Errorf("uploads = %+v, want one with no port", up)
	}
}

func TestGSenderOddReply(t *testing.T) {
	f := &fakeGSender{reply: `{"not":"a list"}`}
	srv := f.start(t)
	if err := (&GSender{URL: srv.URL}).Send("job.nc", []byte("G0\n")); err == nil {
		t.Fatal("no error for an unexpected reply")
	}
	if n := len(f.got()); n != 0 {
		t.Errorf("%d uploads after an unexpected reply", n)
	}
}

func TestGSenderUnreachable(t *testing.T) {
	l, _ := net.Listen("tcp", "127.0.0.1:0")
	url := "http://" + l.Addr().String()
	l.Close()
	err := (&GSender{URL: url}).Send("job.nc", []byte("G0\n"))
	if err == nil || !strings.Contains(err.Error(), "cannot reach gSender") {
		t.Errorf("err = %v, want cannot reach gSender", err)
	}
}

func TestStoreDoesNotRetryNoRetryErrors(t *testing.T) {
	calls := 0
	store := &Store{Dir: t.TempDir(), RetryDelay: time.Millisecond, Receiver: "gSender",
		Deliver: func(string, []byte) error {
			calls++
			return fmt.Errorf("gSender is running a job: %w", ErrNoRetry)
		}}
	if err := store.Load(); err != nil {
		t.Fatal(err)
	}
	store.Add("test", []string{"G21", "G0 X1", "M30"}, true, "")
	job := waitStatus(t, store, StatusFailed)
	if calls != 1 {
		t.Errorf("delivered %d times, want 1", calls)
	}
	if !strings.Contains(job.Detail, "running") {
		t.Errorf("detail = %q", job.Detail)
	}
}

// startCarbideCreate runs a CarbideCreateReceiver on a loopback port.
func startCarbideCreate(t *testing.T, deliver func(string, []byte) error) (string, *Store) {
	t.Helper()
	store := &Store{Dir: t.TempDir(), Deliver: deliver, Receiver: "gSender", RetryDelay: time.Millisecond}
	if err := store.Load(); err != nil {
		t.Fatal(err)
	}
	allow, _ := ParseAllowlist("private")
	cc := &CarbideCreateReceiver{Store: store, Allow: allow, Name: "test", Quiet: 50 * time.Millisecond}
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { l.Close() })
	go cc.Serve(l)
	return l.Addr().String(), store
}

func TestCarbideCreateReceive(t *testing.T) {
	got := make(chan delivery, 1)
	addr, store := startCarbideCreate(t, func(name string, body []byte) error {
		got <- delivery{name, string(body)}
		return nil
	})
	body := "G21\nG90\nG0 X10 Y10\nM30\n"
	// SendCarbide speaks Carbide Create's side of the protocol.
	if err := SendCarbide(addr, "My Job.nc", []byte(body), 5*time.Second); err != nil {
		t.Fatal(err)
	}
	if d := <-got; d.name != "My Job.nc" || d.body != body {
		t.Errorf("delivered %+v", d)
	}
	jobs := store.Jobs()
	if len(jobs) != 1 || jobs[0].Status != StatusDelivered || jobs[0].Name != "My Job.nc" {
		t.Errorf("jobs = %+v", jobs)
	}
}

func TestCarbideCreateRefusedIsNAK(t *testing.T) {
	addr, store := startCarbideCreate(t, func(string, []byte) error {
		return fmt.Errorf("gSender is running a job: %w", ErrNoRetry)
	})
	err := SendCarbide(addr, "job.nc", []byte("G0 X1\nM30\n"), 5*time.Second)
	if err == nil || !strings.Contains(err.Error(), "GCODE_NAK") {
		t.Errorf("err = %v, want GCODE_NAK", err)
	}
	if jobs := store.Jobs(); len(jobs) != 1 || jobs[0].Status != StatusFailed {
		t.Errorf("jobs = %+v", jobs)
	}
}

// Carbide Create's size counts characters, so non-ASCII text makes the
// program longer in bytes than announced. None of it may be lost.
func TestCarbideCreateSizeInCharacters(t *testing.T) {
	got := make(chan string, 1)
	addr, _ := startCarbideCreate(t, func(_ string, body []byte) error {
		got <- string(body)
		return nil
	})
	body := "(Plaque décorée, 25°)\nG0 X1\nM30\n"
	conn, err := net.Dial("tcp", addr)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	buf := make([]byte, 64)
	n, _ := conn.Read(buf)
	if string(buf[:n]) != "STATE: INIT\n" {
		t.Fatalf("greeting %q", buf[:n])
	}
	fmt.Fprintf(conn, "GCODE: C:\\Users\\x\\plaque.nc:%d\n%s", len([]rune(body)), body)
	conn.SetReadDeadline(time.Now().Add(5 * time.Second))
	n, _ = conn.Read(buf)
	if strings.TrimSpace(string(buf[:n])) != "GCODE_ACK" {
		t.Fatalf("reply %q", buf[:n])
	}
	if d := <-got; d != body {
		t.Errorf("delivered %q, want %q", d, body)
	}
}

func TestCarbideCreateAnnounce(t *testing.T) {
	pc, err := net.ListenPacket("udp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer pc.Close()
	done := make(chan struct{})
	defer close(done)
	cc := &CarbideCreateReceiver{Name: MachineName("shop pc;1")}
	go cc.Announce([]string{pc.LocalAddr().String()}, 50*time.Millisecond, done)
	pc.SetReadDeadline(time.Now().Add(2 * time.Second))
	buf := make([]byte, 256)
	n, _, err := pc.ReadFrom(buf)
	if err != nil {
		t.Fatal(err)
	}
	if got, want := string(buf[:n]), "CarbideMotion:667;state:INIT;name:shop-pc-1;"; got != want {
		t.Errorf("announcement %q, want %q", got, want)
	}
}

func TestNormaliseURL(t *testing.T) {
	for in, want := range map[string]string{
		"192.168.1.50:8000":         "http://192.168.1.50:8000",
		"http://192.168.1.50:8000/": "http://192.168.1.50:8000",
		" https://cnc.local ":       "https://cnc.local",
	} {
		if got := normaliseURL(in); got != want {
			t.Errorf("normaliseURL(%q) = %q, want %q", in, got, want)
		}
	}
}
