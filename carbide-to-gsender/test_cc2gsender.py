"""Protocol test: fake gSender API + fake Carbide Create client against cc2gsender.py."""
import json, socket, subprocess, sys, threading, time, os, tempfile
from http.server import BaseHTTPRequestHandler, HTTPServer

BRIDGE = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
    os.path.dirname(os.path.abspath(__file__)), 'cc2gsender.py')
got = {}
workflow = {'state': 'idle'}

class G(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        assert self.path == '/api/controllers', self.path
        body = json.dumps([{'port': '/dev/ttyACM0', 'workflow': dict(workflow)}]).encode()
        self.send_response(200); self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)
    def do_POST(self):
        n = int(self.headers['Content-Length']); body = self.rfile.read(n)
        got['ctype'] = self.headers['Content-Type']; got['body'] = body
        self.send_response(200); self.end_headers(); self.wfile.write(b'{"msg":"Successfully loaded file"}')

srv = HTTPServer(('127.0.0.1', 18999), G)
threading.Thread(target=srv.serve_forever, daemon=True).start()

save = tempfile.mkdtemp()
udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
udp.bind(('0.0.0.0', 6290)); udp.settimeout(6)
p = subprocess.Popen([sys.executable, '-I', BRIDGE, '--gsender-url', 'http://127.0.0.1:18999',
                      '--name', 'test box', '--save-dir', save, '--interval', '1'],
                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
try:
    data, addr = udp.recvfrom(500)
    print('UDP:', data, addr)
    assert data == b'CarbideMotion:667;state:INIT;name:test-box;', data

    def send(name, gcode):
        c = socket.create_connection(('127.0.0.1', 6280), timeout=10)
        st = c.recv(100); assert st == b'STATE: INIT\n', st
        c.sendall(('GCODE: %s:%d\n' % (name, len(gcode))).encode() + gcode + b'\n')
        r = c.recv(100); c.close(); return r

    gcode = b'G21\nG90\nG0 Z5\nG1 X10 Y10 F500\nM30\n' * 2000
    r = send('C:\\Users\\x\\My Job.nc', gcode)
    print('reply:', r)
    assert r == b'GCODE_ACK\n'
    assert gcode in got['body'] and b'name="port"\r\n\r\n/dev/ttyACM0' in got['body']
    assert b'filename="My Job.nc"' in got['body'] and b'VISUALIZER_PRIMARY' in got['body']
    assert open(os.path.join(save, 'My Job.nc'), 'rb').read() == gcode
    print('upload ok, saved ok')

    workflow['state'] = 'running'
    r = send('second.nc', b'G0 X0\n')
    print('while running:', r); assert r == b'GCODE_NAK\n'

    workflow['state'] = 'idle'; srv.shutdown(); srv.server_close()
    r = send('third.nc', b'G0 X0\n')
    print('gSender down:', r); assert r == b'GCODE_NAK\n'
    print('ALL PASS')
finally:
    p.terminate(); out = p.communicate(timeout=5)[0]; print('--- bridge log ---'); print(out)
