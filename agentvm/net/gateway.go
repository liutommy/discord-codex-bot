package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/netip"
	"sync"
	"sync/atomic"
	"time"

	"github.com/containers/gvisor-tap-vsock/pkg/services/forwarder"
	"github.com/containers/gvisor-tap-vsock/pkg/tap"
	"github.com/containers/gvisor-tap-vsock/pkg/types"
	"golang.org/x/net/dns/dnsmessage"
	"gvisor.dev/gvisor/pkg/tcpip"
	"gvisor.dev/gvisor/pkg/tcpip/adapters/gonet"
	"gvisor.dev/gvisor/pkg/tcpip/header"
	"gvisor.dev/gvisor/pkg/tcpip/network/arp"
	"gvisor.dev/gvisor/pkg/tcpip/network/ipv4"
	"gvisor.dev/gvisor/pkg/tcpip/stack"
	"gvisor.dev/gvisor/pkg/tcpip/transport/icmp"
	"gvisor.dev/gvisor/pkg/tcpip/transport/tcp"
	"gvisor.dev/gvisor/pkg/tcpip/transport/udp"
	"gvisor.dev/gvisor/pkg/waiter"
)

const (
	// The VM uses any other address of this network and the gateway as its default route. Each VM
	// has a gateway of its own, so every VM may use the same addresses.
	gatewayIP   = "192.168.127.1"
	gatewayMAC  = "5a:94:ef:e4:0c:dd"
	networkCIDR = "192.168.127.0/24"
	mtu         = 1500

	pendingConnects = 256
	connectTimeout  = 30 * time.Second
	udpIdle         = 90 * time.Second
)

// forwarder.ICMP keeps a socket for up to 5 seconds and does not tell when it is done.
var pingTime = 6 * time.Second

// Gateway is the far end of a VM's network card. It ends each connection of the VM and makes the
// same connection from the host, when the policy allows the address.
type Gateway struct {
	policy *Policy
	record *Record
	dial   func(network, address string, timeout time.Duration) (net.Conn, error)
	ping   func(stack.TransportEndpointID, *stack.PacketBuffer) bool
	max    int64
	active atomic.Int64
	link   *tap.Switch
	stack  *stack.Stack
}

func NewGateway(policy *Policy, record *Record, maxConns int64) (*Gateway, error) {
	g := &Gateway{policy: policy, record: record, dial: net.DialTimeout, max: maxConns, link: tap.NewSwitch(false)}
	endpoint, err := tap.NewLinkEndpoint(false, mtu, gatewayMAC, gatewayIP, nil)
	if err != nil {
		return nil, err
	}
	endpoint.Connect(g.link)
	g.link.Connect(endpoint)
	s := stack.New(stack.Options{
		NetworkProtocols:   []stack.NetworkProtocolFactory{ipv4.NewProtocol, arp.NewProtocol},
		TransportProtocols: []stack.TransportProtocolFactory{tcp.NewProtocol, udp.NewProtocol, icmp.NewProtocol4},
	})
	g.stack = s
	if err := s.CreateNIC(1, endpoint); err != nil {
		return nil, errors.New(err.String())
	}
	address := tcpip.ProtocolAddress{
		Protocol:          ipv4.ProtocolNumber,
		AddressWithPrefix: tcpip.AddrFrom4(netip.MustParseAddr(gatewayIP).As4()).WithPrefix(),
	}
	if err := s.AddProtocolAddress(1, address, stack.AddressProperties{}); err != nil {
		return nil, errors.New(err.String())
	}
	// The stack answers for every address the VM connects to.
	s.SetSpoofing(1, true)
	s.SetPromiscuousMode(1, true)
	network := netip.MustParsePrefix(networkCIDR)
	subnet, err := tcpip.NewSubnet(tcpip.AddrFrom4(network.Addr().As4()), tcpip.MaskFromBytes(net.CIDRMask(network.Bits(), 32)))
	if err != nil {
		return nil, err
	}
	s.SetRouteTable([]tcpip.Route{{Destination: subnet, NIC: 1}})

	s.SetTransportProtocolHandler(tcp.ProtocolNumber, tcp.NewForwarder(s, 0, pendingConnects, g.tcp).HandlePacket)
	s.SetTransportProtocolHandler(udp.ProtocolNumber, udp.NewForwarder(s, g.udp).HandlePacket)
	g.ping = forwarder.ICMP(s, nil, &sync.Mutex{}).HandlePacket
	s.SetTransportProtocolHandler(icmp.ProtocolNumber4, func(id stack.TransportEndpointID, pkt *stack.PacketBuffer) bool {
		if g.admit("icmp", id) != nil {
			return true
		}
		time.AfterFunc(pingTime, func() { g.active.Add(-1) })
		return g.ping(id, pkt)
	})
	return g, nil
}

// Serve carries the VM's packets until the connection closes.
func (g *Gateway) Serve(ctx context.Context, conn net.Conn) error {
	return g.link.Accept(ctx, &card{Conn: conn}, types.VfkitProtocol)
}

// card drops the frames that do not come from the address of the first one. The switch remembers
// each sender for as long as the VM runs, and root in the VM can make up any number of them.
type card struct {
	net.Conn
	mac tcpip.LinkAddress
}

func (c *card) Read(frame []byte) (int, error) {
	for {
		n, err := c.Conn.Read(frame)
		if err != nil {
			return n, err
		}
		if n < header.EthernetMinimumSize {
			continue
		}
		from := header.Ethernet(frame[:n]).SourceAddress()
		if c.mac == "" {
			c.mac = from
		}
		if from == c.mac {
			return n, nil
		}
	}
}

func destination(id stack.TransportEndpointID) netip.AddrPort {
	addr, _ := netip.AddrFromSlice(id.LocalAddress.AsSlice())
	return netip.AddrPortFrom(addr, id.LocalPort)
}

func (g *Gateway) write(event Event) error {
	err := g.record.Write(event)
	if err != nil {
		log.Printf("connection record: %v", err)
	}
	return err
}

// admit records the attempt and counts it as active when it may go ahead.
func (g *Gateway) admit(proto string, id stack.TransportEndpointID) error {
	dst := destination(id)
	err := g.policy.Check(dst.Addr())
	if g.active.Add(1) > g.max && err == nil {
		err = fmt.Errorf("%d connections are open", g.max)
	}
	if err != nil {
		_ = g.write(Event{Event: "deny", Proto: proto, Dst: dst.String(), Detail: err.Error()})
	} else {
		err = g.write(Event{Event: "open", Proto: proto, Dst: dst.String()})
	}
	if err != nil {
		g.active.Add(-1)
	}
	return err
}

func (g *Gateway) tcp(r *tcp.ForwarderRequest) {
	if g.admit("tcp", r.ID()) != nil {
		r.Complete(true)
		return
	}
	defer g.active.Add(-1)
	dst := destination(r.ID()).String()
	out, err := g.dial("tcp4", dst, connectTimeout)
	if err != nil {
		_ = g.write(Event{Event: "fail", Proto: "tcp", Dst: dst, Detail: err.Error()})
		r.Complete(true)
		return
	}
	defer out.Close()
	var wq waiter.Queue
	endpoint, tcpErr := r.CreateEndpoint(&wq)
	r.Complete(false)
	if tcpErr != nil {
		_ = g.write(Event{Event: "fail", Proto: "tcp", Dst: dst, Detail: tcpErr.String()})
		return
	}
	endpoint.SocketOptions().SetKeepAlive(true)
	guest := gonet.NewTCPConn(&wq, endpoint)
	defer guest.Close()

	received := make(chan int64, 1)
	go func() { received <- pipe(guest, out) }()
	sent := pipe(out, guest)
	_ = g.write(Event{Event: "close", Proto: "tcp", Dst: dst, Sent: sent, Recv: <-received})
}

// pipe copies until src ends and passes the end on, so that a peer which has finished sending can
// still receive. A failed copy closes both ends, because the other direction would wait forever.
func pipe(dst, src net.Conn) int64 {
	n, err := io.Copy(dst, src)
	half, ok := dst.(interface{ CloseWrite() error })
	if err != nil || !ok || half.CloseWrite() != nil {
		dst.Close()
		src.Close()
	}
	return n
}

func (g *Gateway) udp(r *udp.ForwarderRequest) bool {
	if g.admit("udp", r.ID()) != nil {
		return true
	}
	dst := destination(r.ID())
	var wq waiter.Queue
	endpoint, tcpErr := r.CreateEndpoint(&wq)
	if tcpErr != nil {
		g.active.Add(-1)
		_ = g.write(Event{Event: "fail", Proto: "udp", Dst: dst.String(), Detail: tcpErr.String()})
		return true
	}
	guest := gonet.NewUDPConn(&wq, endpoint)
	go func() {
		defer g.active.Add(-1)
		defer guest.Close()
		out, err := g.dial("udp4", dst.String(), connectTimeout)
		if err != nil {
			_ = g.write(Event{Event: "fail", Proto: "udp", Dst: dst.String(), Detail: err.Error()})
			return
		}
		defer out.Close()
		var last atomic.Int64
		received := make(chan int64, 1)
		go func() { received <- datagrams(guest, out, &last, nil) }()
		sent := datagrams(out, guest, &last, func(packet []byte) {
			if dst.Port() == 53 {
				g.question(dst.String(), packet)
			}
		})
		_ = g.write(Event{Event: "close", Proto: "udp", Dst: dst.String(), Sent: sent, Recv: <-received})
	}()
	return true
}

// datagrams copies packets until neither direction has carried one for udpIdle. A refused packet
// is not the end: a UDP socket reports it on the next call and stays usable.
func datagrams(dst, src net.Conn, last *atomic.Int64, seen func([]byte)) int64 {
	var total int64
	packet := make([]byte, 65535)
	last.Store(time.Now().UnixNano())
	for {
		_ = src.SetReadDeadline(time.Now().Add(udpIdle))
		n, err := src.Read(packet)
		if err != nil {
			idle := time.Since(time.Unix(0, last.Load())) >= udpIdle
			if idle || errors.Is(err, net.ErrClosed) || errors.Is(err, io.EOF) {
				return total
			}
			var timeout net.Error
			if !errors.As(err, &timeout) || !timeout.Timeout() {
				time.Sleep(10 * time.Millisecond)
			}
			continue
		}
		last.Store(time.Now().UnixNano())
		if seen != nil {
			seen(packet[:n])
		}
		if _, err := dst.Write(packet[:n]); err == nil {
			total += int64(n)
		}
	}
}

// question records the name a DNS query asks for: the record otherwise holds addresses only.
func (g *Gateway) question(server string, packet []byte) {
	var parser dnsmessage.Parser
	if _, err := parser.Start(packet); err != nil {
		return
	}
	if q, err := parser.Question(); err == nil {
		_ = g.write(Event{Event: "dns", Proto: "udp", Dst: server, Detail: q.Name.String() + " " + q.Type.String()})
	}
}
