package main

import (
	"bufio"
	"errors"
	"fmt"
	"net"
	"net/netip"
	"os"
	"strings"
	"sync"
	"time"
)

// Address ranges that are not the public internet and that netip.Addr has no predicate for.
var reserved = parsePrefixes(
	"0.0.0.0/8",       // "this network"
	"100.64.0.0/10",   // carrier-grade NAT, also Tailscale
	"192.0.0.0/24",    // IETF protocol assignments
	"192.0.2.0/24",    // documentation
	"192.88.99.0/24",  // 6to4 relay
	"198.18.0.0/15",   // benchmarking, also used by VPN and proxy clients
	"198.51.100.0/24", // documentation
	"203.0.113.0/24",  // documentation
	"240.0.0.0/4",     // reserved and broadcast
)

func parsePrefixes(texts ...string) []netip.Prefix {
	prefixes := make([]netip.Prefix, len(texts))
	for i, text := range texts {
		prefixes[i] = netip.MustParsePrefix(text)
	}
	return prefixes
}

// Policy decides which addresses a VM may reach: the public internet, and neither this host nor
// any network it is attached to.
type Policy struct {
	// interfaces lists the host's own addresses with their prefixes. It is asked for each
	// connection, because VPN and VM networks come and go while a VM runs.
	interfaces func() ([]net.Addr, error)
	denyFile   string

	mu      sync.Mutex
	extra   []netip.Prefix
	modTime time.Time
}

// NewPolicy reads denyFile, which holds one address or prefix per line and names what no range can
// tell, such as the public address of the home router. An empty path means no such file.
func NewPolicy(denyFile string) (*Policy, error) {
	p := &Policy{interfaces: net.InterfaceAddrs, denyFile: denyFile}
	if denyFile != "" {
		if err := p.reload(); err != nil {
			return nil, err
		}
	}
	return p, nil
}

func (p *Policy) reload() error {
	info, err := os.Stat(p.denyFile)
	if err != nil {
		return err
	}
	if info.ModTime().Equal(p.modTime) {
		return nil
	}
	file, err := os.Open(p.denyFile)
	if err != nil {
		return err
	}
	defer file.Close()
	var prefixes []netip.Prefix
	lines := bufio.NewScanner(file)
	for lines.Scan() {
		text, _, _ := strings.Cut(lines.Text(), "#")
		if text = strings.TrimSpace(text); text == "" {
			continue
		}
		if addr, err := netip.ParseAddr(text); err == nil {
			prefixes = append(prefixes, netip.PrefixFrom(addr, addr.BitLen()))
			continue
		}
		prefix, err := netip.ParsePrefix(text)
		if err != nil {
			return fmt.Errorf("%s: %w", p.denyFile, err)
		}
		prefixes = append(prefixes, prefix)
	}
	if err := lines.Err(); err != nil {
		return err
	}
	p.extra, p.modTime = prefixes, info.ModTime()
	return nil
}

func (p *Policy) denied() ([]netip.Prefix, error) {
	if p.denyFile == "" {
		return nil, nil
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	err := p.reload()
	return p.extra, err
}

// Check returns why addr is out of reach, or nil when a VM may connect to it. A policy that cannot
// be read refuses everything.
func (p *Policy) Check(addr netip.Addr) error {
	addr = addr.Unmap()
	if !addr.Is4() {
		return errors.New("not IPv4")
	}
	if !addr.IsGlobalUnicast() || addr.IsPrivate() || contains(reserved, addr) {
		return errors.New("not a public address")
	}
	extra, err := p.denied()
	if err != nil {
		return fmt.Errorf("deny file: %w", err)
	}
	if contains(extra, addr) {
		return errors.New("in the deny file")
	}
	own, err := p.interfaces()
	if err != nil {
		return fmt.Errorf("host interfaces: %w", err)
	}
	for _, entry := range own {
		if network, ok := entry.(*net.IPNet); ok && network.Contains(addr.AsSlice()) {
			return errors.New("on a network of this host")
		}
	}
	return nil
}

func contains(prefixes []netip.Prefix, addr netip.Addr) bool {
	for _, prefix := range prefixes {
		if prefix.Contains(addr) {
			return true
		}
	}
	return false
}
