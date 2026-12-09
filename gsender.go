package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"mime/multipart"
	"net/http"
	"net/textproto"
	"strings"
	"time"
)

// ErrNoRetry marks a delivery failure that must not be retried automatically,
// such as gSender being in the middle of a job.
var ErrNoRetry = errors.New("not retried")

// GSender loads jobs into gSender through the HTTP API its own interface
// uses (gSender 1.5 or later, with Remote Mode switched on):
//
//	GET  /api/controllers  -> [{"port": "/dev/ttyACM0", "workflow": {"state": "idle"}}, ...]
//	POST /api/file         multipart: gcode (the file), port, visualizer=VISUALIZER_PRIMARY
//
// POST /api/file loads the file into the connected controller and shows it on
// every screen attached to gSender. Loading never starts the machine.
type GSender struct {
	URL    string // e.g. http://127.0.0.1:8000
	Client *http.Client
}

type gsenderController struct {
	Port     string `json:"port"`
	Workflow struct {
		State string `json:"state"`
	} `json:"workflow"`
}

func (g *GSender) client() *http.Client {
	if g.Client != nil {
		return g.Client
	}
	return &http.Client{Timeout: 30 * time.Second}
}

func (g *GSender) base() string { return strings.TrimRight(g.URL, "/") }

// state returns the controller port to load into ("" if gSender is not
// connected to a machine) and an error if gSender is busy with a job.
func (g *GSender) state() (string, error) {
	resp, err := g.client().Get(g.base() + "/api/controllers")
	if err != nil {
		return "", fmt.Errorf("cannot reach gSender at %s (is it open, with Remote Mode on?): %w", g.URL, err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return "", fmt.Errorf("gSender at %s answered %s when asked for its state", g.URL, resp.Status)
	}
	var list []gsenderController
	if err := json.NewDecoder(io.LimitReader(resp.Body, 4<<20)).Decode(&list); err != nil {
		return "", fmt.Errorf("unexpected reply from gSender at %s: %w", g.URL, err)
	}
	port := ""
	for _, c := range list {
		if port == "" {
			port = c.Port
		}
		if s := c.Workflow.State; s != "" && s != "idle" {
			return "", fmt.Errorf("gSender is %s a job, so the loaded file was not replaced: %w", s, ErrNoRetry)
		}
	}
	return port, nil
}

// Send loads one program into gSender. It refuses while gSender is running
// or paused on a job.
func (g *GSender) Send(name string, body []byte) error {
	port, err := g.state()
	if err != nil {
		return err
	}

	var buf bytes.Buffer
	mw := multipart.NewWriter(&buf)
	if port != "" {
		mw.WriteField("port", port)
	}
	mw.WriteField("visualizer", "VISUALIZER_PRIMARY")
	h := make(textproto.MIMEHeader)
	h.Set("Content-Disposition", fmt.Sprintf(`form-data; name="gcode"; filename="%s"`, asciiName(name)))
	h.Set("Content-Type", "application/octet-stream")
	part, _ := mw.CreatePart(h)
	part.Write(body)
	mw.Close()

	resp, err := g.client().Post(g.base()+"/api/file", mw.FormDataContentType(), &buf)
	if err != nil {
		return fmt.Errorf("upload to gSender failed: %w", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		msg, _ := io.ReadAll(io.LimitReader(resp.Body, 300))
		return fmt.Errorf("gSender refused the file: %s %s", resp.Status, strings.TrimSpace(string(msg)))
	}
	return nil
}

// asciiName makes a file name safe for gSender, which reads multipart file
// names as Latin-1: common accented letters lose their accent (é -> e), other
// non-ASCII characters and quotes become "_".
func asciiName(name string) string {
	var b strings.Builder
	for _, r := range name {
		switch {
		case r == '"' || r == '\\' || r < 0x20:
			b.WriteRune('_')
		case r < 0x80:
			b.WriteRune(r)
		default:
			if s, ok := unaccent[r]; ok {
				b.WriteString(s)
			} else {
				b.WriteRune('_')
			}
		}
	}
	if s := strings.TrimSpace(b.String()); s != "" {
		return s
	}
	return "job.nc"
}

var unaccent = func() map[rune]string {
	m := map[rune]string{'ß': "ss", 'æ': "ae", 'Æ': "AE", 'ø': "o", 'Ø': "O", 'œ': "oe", 'Œ': "OE", '°': "deg"}
	groups := map[string]string{
		"a": "àáâãäåā", "A": "ÀÁÂÃÄÅĀ", "c": "çćč", "C": "ÇĆČ", "e": "èéêëēěę", "E": "ÈÉÊËĒĚĘ",
		"i": "ìíîïī", "I": "ÌÍÎÏĪ", "n": "ñńň", "N": "ÑŃŇ", "o": "òóôõöō", "O": "ÒÓÔÕÖŌ",
		"u": "ùúûüūů", "U": "ÙÚÛÜŪŮ", "y": "ýÿ", "Y": "ÝŸ", "s": "śš", "S": "ŚŠ", "z": "źżž", "Z": "ŹŻŽ",
		"l": "ł", "L": "Ł", "r": "ř", "R": "Ř", "d": "ď", "D": "Ď", "t": "ť", "T": "Ť",
	}
	for plain, accented := range groups {
		for _, r := range accented {
			m[r] = plain
		}
	}
	return m
}()
