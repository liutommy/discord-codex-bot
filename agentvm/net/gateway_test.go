package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/netip"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/containers/gvisor-tap-vsock/pkg/transport"
	"golang.org/x/net/dns/dnsmessage"
	"gvisor.dev/gvisor/pkg/buffer"
	"gvisor.dev/gvisor/pkg/tcpip"
	"gvisor.dev/gvisor/pkg/tcpip/adapters/gonet"
	"gvisor.dev/gvisor/pkg/tcpip/header"
	"gvisor.dev/gvisor/pkg/tcpip/link/channel"
	"gvisor.dev/gvisor/pkg/tcpip/link/ethernet"
	"gvisor.dev/gvisor/pkg/tcpip/network/arp"
	"gvisor.dev/gvisor/pkg/tcpip/network/ipv4"
	"gvisor.dev/gvisor/pkg/tcpip/stack"
	"gvisor.dev/gvisor/pkg/tcpip/transport/tcp"
	"gvisor.dev/gvisor/pkg/tcpip/transport/udp"
)

// gateway is gatewayMAC in the form that a frame holds.
const gateway = tcpip.LinkAddress("\x5a\x94\xef\xe4\x0c\xdd")

const public = "93.184.215.14" // any public address; the tests never leave this host

// guest is a network stack in the place of the VM, on the far side of a real vfkit socket.
type guest struct {
	*stack.Stack
	gateway *Gateway
	card    net.Conn
	record  string
	dialled chan string
}

// newGuest starts a gateway whose outgoing connections all reach target instead of the internet.
func newGuest(t *testing.T, target string, maxConns int64) *guest {
	t.Helper()
	dir, err := os.MkdirTemp("", "vm") // t.TempDir is too long for a socket path on macOS
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	g := &guest{record: filepath.Join(dir, "record"), dialled: make(chan string, 100)}
	policy, err := NewPolicy("")
	if err != nil {
		t.Fatal(err)
	}
	record, err := OpenRecord(g.record, "42", 1<<20, 2)
	if err != nil {
		t.Fatal(err)
	}
	if g.gateway, err = NewGateway(policy, record, maxConns); err != nil {
		t.Fatal(err)
	}
	g.gateway.dial = func(network, address string, timeout time.Duration) (net.Conn, error) {
		g.dialled <- address
		return net.DialTimeout(network, target, timeout)
	}
	listener, err := transport.ListenUnixgram("unixgram://" + filepath.Join(dir, "gw"))
	if err != nil {
		t.Fatal(err)
	}
	card, err := net.DialUnix("unixgram",
		&net.UnixAddr{Name: filepath.Join(dir, "vm"), Net: "unixgram"},
		&net.UnixAddr{Name: filepath.Join(dir, "gw"), Net: "unixgram"})
	if err != nil {
		t.Fatal(err)
	}
	g.card = card
	ctx, cancel := context.WithCancel(context.Background())
	served := make(chan struct{})
	t.Cleanup(func() {
		cancel()
		card.Close()
		listener.Close()
		<-served // the gateway's stack must not go while it still gets packets
		g.gateway.stack.Destroy()
	})
	go func() {
		defer close(served)
		conn, err := transport.AcceptVfkit(listener)
		if err == nil {
			_ = g.gateway.Serve(ctx, conn)
		}
	}()

	wire := channel.New(512, mtu, "\x5a\x00\x00\x00\x00\x02")
	g.Stack = stack.New(stack.Options{
		NetworkProtocols:   []stack.NetworkProtocolFactory{ipv4.NewProtocol, arp.NewProtocol},
		TransportProtocols: []stack.TransportProtocolFactory{tcp.NewProtocol, udp.NewProtocol},
	})
	if err := g.CreateNIC(1, ethernet.New(wire)); err != nil {
		t.Fatal(err)
	}
	address := tcpip.ProtocolAddress{Protocol: ipv4.ProtocolNumber, AddressWithPrefix: tcpip.AddressWithPrefix{
		Address: ip("192.168.127.2"), PrefixLen: 24}}
	if err := g.AddProtocolAddress(1, address, stack.AddressProperties{}); err != nil {
		t.Fatal(err)
	}
	g.SetRouteTable([]tcpip.Route{
		{Destination: address.AddressWithPrefix.Subnet(), NIC: 1},
		{Destination: header.IPv4EmptySubnet, Gateway: ip(gatewayIP), NIC: 1},
	})
	t.Cleanup(g.Stack.Destroy)
	go func() {
		for {
			pkt := wire.ReadContext(ctx)
			if pkt == nil {
				return
			}
			_, _ = card.Write(pkt.ToView().AsSlice())
			pkt.DecRef()
		}
	}()
	go func() {
		frame := make([]byte, 65535)
		for {
			n, err := card.Read(frame)
			if err != nil {
				return
			}
			pkt := stack.NewPacketBuffer(stack.PacketBufferOptions{Payload: buffer.MakeWithData(append([]byte(nil), frame[:n]...))})
			wire.InjectInbound(0, pkt)
			pkt.DecRef()
		}
	}()
	return g
}

func ip(text string) tcpip.Address { return tcpip.AddrFrom4(netip.MustParseAddr(text).As4()) }

func (g *guest) connect(t *testing.T, addr string, port uint16) (*gonet.TCPConn, error) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	return gonet.DialContextTCP(ctx, g.Stack, tcpip.FullAddress{NIC: 1, Addr: ip(addr), Port: port}, ipv4.ProtocolNumber)
}

// wait returns the first recorded event of a kind.
func (g *guest) wait(t *testing.T, kind string) Event {
	t.Helper()
	for deadline := time.Now().Add(5 * time.Second); time.Now().Before(deadline); time.Sleep(10 * time.Millisecond) {
		for _, event := range events(t, g.record) {
			if event.Event == kind {
				return event
			}
		}
	}
	t.Fatalf("no %q event in %v", kind, events(t, g.record))
	return Event{}
}

func events(t *testing.T, path string) (found []Event) {
	t.Helper()
	file, err := os.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer file.Close()
	for lines := bufio.NewScanner(file); lines.Scan(); {
		var event Event
		if json.Unmarshal(lines.Bytes(), &event) == nil {
			found = append(found, event)
		}
	}
	return found
}

func listen(t *testing.T, serve func(net.Conn)) string {
	t.Helper()
	listener, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { listener.Close() })
	go func() {
		for {
			conn, err := listener.Accept()
			if err != nil {
				return
			}
			go serve(conn)
		}
	}()
	return listener.Addr().String()
}

// The server answers only after the client has finished sending, as `nc -N` or `ssh host cmd < f`
// need, and the transfer is large enough to need flow control in both directions.
func TestTCPCarriesBothDirectionsAndHalfClose(t *testing.T) {
	g := newGuest(t, listen(t, func(conn net.Conn) {
		defer conn.Close()
		body, _ := io.ReadAll(conn)
		_, _ = conn.Write(body)
	}), 10)
	conn, err := g.connect(t, public, 443)
	if err != nil {
		t.Fatal(err)
	}
	size := 1 << 20
	if testing.Short() { // for -race, under which gVisor is a hundred times slower
		size = 1 << 16
	}
	body := strings.Repeat("0123456789abcdef", size/16)
	go func() {
		_, _ = io.WriteString(conn, body)
		_ = conn.CloseWrite()
	}()
	_ = conn.SetReadDeadline(time.Now().Add(20 * time.Second))
	got, err := io.ReadAll(conn)
	if err != nil || string(got) != body {
		t.Fatalf("got %d bytes, want %d: %v", len(got), len(body), err)
	}
	if dialled := <-g.dialled; dialled != public+":443" {
		t.Errorf("dialled %s", dialled)
	}
	closed := g.wait(t, "close")
	if closed.Member != "42" || closed.Dst != public+":443" || closed.Sent != int64(len(body)) || closed.Recv != int64(len(body)) {
		t.Errorf("recorded %+v", closed)
	}
}

func TestRefusedAddressesAreNeverDialled(t *testing.T) {
	g := newGuest(t, listen(t, func(conn net.Conn) { conn.Close() }), 10)
	for _, addr := range []string{"192.168.1.1", "10.0.0.1", "172.31.254.1", "100.100.100.100", "169.254.169.254", gatewayIP} {
		if conn, err := g.connect(t, addr, 80); err == nil {
			conn.Close()
			t.Errorf("%s: connected", addr)
		}
		from, err := gonet.DialUDP(g.Stack, nil, &tcpip.FullAddress{NIC: 1, Addr: ip(addr), Port: 53}, ipv4.ProtocolNumber)
		if err != nil {
			t.Fatal(err)
		}
		_, _ = from.Write([]byte("x"))
		from.Close()
	}
	time.Sleep(200 * time.Millisecond)
	if len(g.dialled) != 0 {
		t.Errorf("dialled %s", <-g.dialled)
	}
	denied := map[string]bool{}
	for _, event := range events(t, g.record) {
		if event.Event == "deny" {
			denied[event.Proto+" "+event.Dst] = true
		}
	}
	if len(denied) != 12 {
		t.Errorf("recorded refusals: %v", denied)
	}
}

func TestUDPCarriesRepliesAndRecordsDNSNames(t *testing.T) {
	server, err := net.ListenPacket("udp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer server.Close()
	go func() {
		packet := make([]byte, 2048)
		for {
			n, from, err := server.ReadFrom(packet)
			if err != nil {
				return
			}
			_, _ = server.WriteTo(packet[:n], from)
		}
	}()
	g := newGuest(t, server.LocalAddr().String(), 10)
	query := dnsmessage.Message{Questions: []dnsmessage.Question{{
		Name: dnsmessage.MustNewName("pypi.org."), Type: dnsmessage.TypeA, Class: dnsmessage.ClassINET}}}
	packet, err := query.Pack()
	if err != nil {
		t.Fatal(err)
	}
	conn, err := gonet.DialUDP(g.Stack, nil, &tcpip.FullAddress{NIC: 1, Addr: ip("1.1.1.1"), Port: 53}, ipv4.ProtocolNumber)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	for range 3 {
		if _, err := conn.Write(packet); err != nil {
			t.Fatal(err)
		}
		reply := make([]byte, 2048)
		_ = conn.SetReadDeadline(time.Now().Add(5 * time.Second))
		if n, err := conn.Read(reply); err != nil || string(reply[:n]) != string(packet) {
			t.Fatalf("reply %q: %v", reply[:n], err)
		}
	}
	if asked := g.wait(t, "dns"); asked.Detail != "pypi.org. TypeA" {
		t.Errorf("recorded %+v", asked)
	}
}

func TestConnectionLimitFreesUp(t *testing.T) {
	g := newGuest(t, listen(t, func(conn net.Conn) { _, _ = io.Copy(io.Discard, conn); conn.Close() }), 1)
	first, err := g.connect(t, public, 1)
	if err != nil {
		t.Fatal(err)
	}
	if second, err := g.connect(t, public, 2); err == nil {
		second.Close()
		t.Fatal("a second connection was made")
	}
	first.Close()
	g.wait(t, "close")
	third, err := g.connect(t, public, 3)
	if err != nil {
		t.Fatalf("after the first closed: %v", err)
	}
	third.Close()
}

func TestPingsCountAsConnectionsUntilTheyAreOver(t *testing.T) {
	defer func(was time.Duration) { pingTime = was }(pingTime)
	pingTime = 500 * time.Millisecond
	g := newGuest(t, "", 2)
	g.gateway.ping = func(stack.TransportEndpointID, *stack.PacketBuffer) bool { return true }
	ping := func(seq uint16) {
		frame := make([]byte, header.EthernetMinimumSize+header.IPv4MinimumSize+header.ICMPv4MinimumSize)
		header.Ethernet(frame).Encode(&header.EthernetFields{
			SrcAddr: "\x5a\x00\x00\x00\x00\x02", DstAddr: gateway, Type: ipv4.ProtocolNumber})
		packet := header.IPv4(frame[header.EthernetMinimumSize:])
		packet.Encode(&header.IPv4Fields{TotalLength: uint16(len(packet)), TTL: 64,
			Protocol: uint8(header.ICMPv4ProtocolNumber), SrcAddr: ip("192.168.127.2"), DstAddr: ip(public)})
		packet.SetChecksum(^packet.CalculateChecksum())
		echo := header.ICMPv4(packet.Payload())
		echo.SetType(header.ICMPv4Echo)
		echo.SetSequence(seq)
		echo.SetChecksum(header.ICMPv4Checksum(echo, 0))
		if _, err := g.card.Write(frame); err != nil {
			t.Fatal(err)
		}
	}
	for seq := range uint16(3) {
		ping(seq)
	}
	if denied := g.wait(t, "deny"); denied.Proto != "icmp" || !strings.Contains(denied.Detail, "are open") {
		t.Errorf("recorded %+v", denied)
	}
	for deadline := time.Now().Add(5 * time.Second); g.gateway.active.Load() != 0; time.Sleep(10 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatalf("%d still count", g.gateway.active.Load())
		}
	}
}

func TestMadeUpSendersAreNotRemembered(t *testing.T) {
	g := newGuest(t, listen(t, func(conn net.Conn) { conn.Close() }), 10)
	connect := func() {
		conn, err := g.connect(t, public, 443)
		if err != nil {
			t.Fatal(err)
		}
		conn.Close()
	}
	connect()
	frame := make([]byte, 60)
	for i := range 100 {
		header.Ethernet(frame).Encode(&header.EthernetFields{
			SrcAddr: tcpip.LinkAddress([]byte{0x5a, 0, 0, 0, 1, byte(i)}), DstAddr: gateway, Type: 0x88b5})
		if _, err := g.card.Write(frame); err != nil {
			t.Fatal(err)
		}
	}
	connect() // the gateway takes the frames in order, so it has seen the others now
	if senders := g.gateway.link.CAM(); len(senders) != 1 {
		t.Errorf("%d senders remembered", len(senders))
	}
}

func TestAConnectionThatCannotBeRecordedIsNotMade(t *testing.T) {
	g := newGuest(t, listen(t, func(conn net.Conn) { conn.Close() }), 10)
	g.gateway.record.file.Close()
	if conn, err := g.connect(t, public, 443); err == nil {
		conn.Close()
		t.Error("connected")
	}
	if len(g.dialled) != 0 {
		t.Error("dialled")
	}
}

func TestPolicy(t *testing.T) {
	file := filepath.Join(t.TempDir(), "deny")
	if err := os.WriteFile(file, []byte("# the router\n8.8.4.4 # comment\n\n9.9.9.0/24\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	policy, err := NewPolicy(file)
	if err != nil {
		t.Fatal(err)
	}
	lan := &net.IPNet{IP: net.IPv4(140, 112, 1, 5), Mask: net.CIDRMask(24, 32)}
	policy.interfaces = func() ([]net.Addr, error) { return []net.Addr{lan}, nil }
	for _, text := range []string{"8.8.8.8", "1.1.1.1", "100.63.255.255", "100.128.0.1", "172.32.0.1", "140.112.2.1", "::ffff:8.8.8.8"} {
		if err := policy.Check(netip.MustParseAddr(text)); err != nil {
			t.Errorf("%s: %v", text, err)
		}
	}
	for _, text := range []string{
		"127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.0.1", "169.254.169.254", "100.64.0.1", "100.127.255.255",
		"0.0.0.0", "0.1.2.3", "224.0.0.251", "239.255.255.250", "255.255.255.255", "240.0.0.1", "198.18.0.1",
		"8.8.4.4", "9.9.9.9", "140.112.1.77", "::ffff:127.0.0.1", "::1", "fe80::1", "fd00::1", "2606:4700::1111",
	} {
		if policy.Check(netip.MustParseAddr(text)) == nil {
			t.Errorf("%s: allowed", text)
		}
	}

	if err := os.WriteFile(file, []byte("8.8.8.8\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	_ = os.Chtimes(file, time.Now(), time.Now().Add(time.Second))
	if policy.Check(netip.MustParseAddr("8.8.8.8")) == nil {
		t.Error("a changed deny file was not read again")
	}
	policy.interfaces = func() ([]net.Addr, error) { return nil, errors.New("no list") }
	if policy.Check(netip.MustParseAddr("1.1.1.1")) == nil {
		t.Error("allowed without knowing the host's networks")
	}
	os.Remove(file)
	policy.interfaces = net.InterfaceAddrs
	if policy.Check(netip.MustParseAddr("1.1.1.1")) == nil {
		t.Error("allowed without the deny file")
	}
	if _, err := NewPolicy(file); err == nil {
		t.Error("started without the deny file")
	}
}

func TestRecordKeepsABoundedNumberOfFiles(t *testing.T) {
	for _, keep := range []int{1, 3} {
		path := filepath.Join(t.TempDir(), "record")
		record, err := OpenRecord(path, "42", 1000, keep)
		if err != nil {
			t.Fatal(err)
		}
		for range 200 {
			if err := record.Write(Event{Event: "open", Proto: "tcp", Dst: public + ":443"}); err != nil {
				t.Fatal(err)
			}
		}
		files, _ := filepath.Glob(path + "*")
		if len(files) != keep {
			t.Fatalf("keep %d: %v", keep, files)
		}
		for _, file := range files {
			if info, _ := os.Stat(file); info.Size() > 1000 || info.Mode().Perm() != 0o600 {
				t.Errorf("%s: %d bytes, mode %v", file, info.Size(), info.Mode())
			}
		}
	}
}
