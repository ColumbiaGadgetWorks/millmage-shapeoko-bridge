package main

import (
	"bufio"
	"bytes"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"
)

// CarbideCreateReceiver lets Carbide Create's "Send to Carbide Motion" button
// deliver a job to the bridge, which then hands it on like a MillMage job.
// It plays Carbide Motion's side of the protocol (read from Carbide Create 8
// and Carbide Motion build 667):
//
//	discovery  Carbide Motion broadcasts "CarbideMotion:<build>;state:<state>;name:<name>;"
//	           to UDP port 6290; Carbide Create lists each sender as a machine.
//	transfer   Carbide Create connects to TCP port 6280 on that machine.
//	           send  STATE: INIT
//	           recv  GCODE: <name>:<size>\n<program>
//	           send  GCODE_ACK (or GCODE_NAK, which Carbide Create shows as "GCode not accepted")
//
// Only use it where Carbide Motion is not running, since both need port 6280.
type CarbideCreateReceiver struct {
	Store *Store
	Allow Allowlist
	Name  string // machine name shown in Carbide Create
	// Quiet is how long to keep reading after the announced size has
	// arrived, because Carbide Create counts characters, not bytes.
	Quiet time.Duration
}

const (
	carbideCreatePort         = "6280"
	carbideCreateAnnouncePort = "6290"
	carbideMotionBuild        = 667 // the Carbide Motion build the bridge claims to be
	maxCarbideCreateJob       = 200 << 20
)

var carbideCreateHeader = regexp.MustCompile(`^\s*GCODE:(.*):(\d+)\s*$`)

// MachineName turns a host name into a name Carbide Create can show.
func MachineName(s string) string {
	s = strings.Map(func(r rune) rune {
		if r == ';' || r == ':' || r <= ' ' {
			return '-'
		}
		return r
	}, s)
	if s == "" {
		return "gSender"
	}
	return s
}

// Announce broadcasts the discovery message to each target every interval
// until done is closed.
func (c *CarbideCreateReceiver) Announce(targets []string, interval time.Duration, done <-chan struct{}) {
	msg := []byte(fmt.Sprintf("CarbideMotion:%d;state:INIT;name:%s;", carbideMotionBuild, MachineName(c.Name)))
	pc, err := net.ListenPacket("udp4", ":0")
	if err != nil {
		log.Printf("Carbide Create: cannot announce: %v", err)
		return
	}
	defer pc.Close()
	var addrs []*net.UDPAddr
	for _, t := range targets {
		if !strings.Contains(t, ":") {
			t = net.JoinHostPort(t, carbideCreateAnnouncePort)
		}
		a, err := net.ResolveUDPAddr("udp4", t)
		if err != nil {
			log.Printf("Carbide Create: bad broadcast address %q: %v", t, err)
			continue
		}
		addrs = append(addrs, a)
	}
	tick := time.NewTicker(interval)
	defer tick.Stop()
	warned := map[string]bool{}
	for {
		for _, a := range addrs {
			if _, err := pc.WriteTo(msg, a); err != nil && !warned[a.String()] {
				warned[a.String()] = true
				log.Printf("Carbide Create: announcing to %s failed: %v", a, err)
			}
		}
		select {
		case <-done:
			return
		case <-tick.C:
		}
	}
}

// Serve accepts Carbide Create transfers on l until it is closed.
func (c *CarbideCreateReceiver) Serve(l net.Listener) error {
	for {
		conn, err := l.Accept()
		if err != nil {
			return err
		}
		if !c.Allow.Permits(conn.RemoteAddr()) {
			log.Printf("Carbide Create: refused connection from %s (not in the allow list)", conn.RemoteAddr())
			conn.Close()
			continue
		}
		go c.handle(conn)
	}
}

func (c *CarbideCreateReceiver) handle(conn net.Conn) {
	defer conn.Close()
	remote := conn.RemoteAddr().String()
	conn.SetDeadline(time.Now().Add(2 * time.Minute))
	if _, err := io.WriteString(conn, "STATE: INIT\n"); err != nil {
		return
	}
	r := bufio.NewReaderSize(conn, 64<<10)
	name, body, err := c.receive(conn, r)
	if err != nil {
		if !errors.Is(err, io.EOF) {
			log.Printf("Carbide Create: transfer from %s failed: %v", remote, err)
			io.WriteString(conn, "GCODE_NAK\n")
		}
		return
	}
	conn.SetDeadline(time.Now().Add(2 * time.Minute))
	if _, err := c.Store.Receive("Carbide Create ("+remote+")", name, body); err != nil {
		io.WriteString(conn, "GCODE_NAK\n")
		return
	}
	io.WriteString(conn, "GCODE_ACK\n")
}

func (c *CarbideCreateReceiver) receive(conn net.Conn, r *bufio.Reader) (string, []byte, error) {
	header, err := r.ReadSlice('\n')
	if err != nil {
		if errors.Is(err, bufio.ErrBufferFull) {
			return "", nil, errors.New("header line too long")
		}
		return "", nil, err // EOF: Carbide Create only checked the state
	}
	m := carbideCreateHeader.FindSubmatch(header)
	if m == nil {
		return "", nil, fmt.Errorf("unexpected header %q", truncate(string(header), 100))
	}
	size, err := strconv.Atoi(string(m[2]))
	if err != nil || size <= 0 || size > maxCarbideCreateJob {
		return "", nil, fmt.Errorf("bad size in header %q", truncate(string(header), 100))
	}
	name := strings.TrimSpace(filepath.Base(strings.ReplaceAll(string(m[1]), `\`, "/")))
	if name == "" || name == "." || name == "/" {
		name = "carbide-create.nc"
	}

	body := make([]byte, size)
	if _, err := io.ReadFull(r, body); err != nil {
		return "", nil, fmt.Errorf("program cut short: %w", err)
	}
	// The size counts characters, so a program with non-ASCII text has more
	// bytes than announced. Take whatever follows until the sender goes quiet.
	quiet := c.Quiet
	if quiet == 0 {
		quiet = 500 * time.Millisecond
	}
	var rest bytes.Buffer
	for {
		conn.SetReadDeadline(time.Now().Add(quiet))
		chunk := make([]byte, 32<<10)
		n, err := r.Read(chunk)
		rest.Write(chunk[:n])
		if err != nil || rest.Len() > maxCarbideCreateJob {
			break
		}
	}
	body = append(body, rest.Bytes()...)
	for bytes.HasSuffix(body, []byte("\n\n")) {
		body = body[:len(body)-1]
	}
	if len(body) > 0 && body[len(body)-1] != '\n' {
		body = append(body, '\n')
	}
	return name, body, nil
}

func truncate(s string, n int) string {
	if len(s) > n {
		return s[:n] + "..."
	}
	return s
}

// Receive saves a whole program that arrived in one piece (from Carbide
// Create) and delivers it once, waiting for the result so the sender can be
// told whether it was accepted.
func (s *Store) Receive(source, name string, body []byte) (*Job, error) {
	job, err := s.save(source, name, body, strings.Count(string(body), "\n"))
	if err != nil {
		return job, err
	}
	if s.Deliver == nil {
		s.set(job, StatusSaved, "Saved to "+filepath.Join(s.Dir, job.File))
		return job, nil
	}
	s.sendMu.Lock()
	defer s.sendMu.Unlock()
	if err := s.Deliver(s.deliverName(job), body); err != nil {
		s.set(job, StatusFailed, err.Error())
		return job, err
	}
	s.set(job, StatusDelivered, s.ackDetail(len(body)))
	return job, nil
}
