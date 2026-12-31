// Command agentvm-net is the network of one agent VM. vfkit hands it the packets of the VM's
// network card over a unix socket; it lets the VM reach the public internet, refuses this host and
// the networks it is attached to, and records each connection.
package main

import (
	"context"
	"flag"
	"log"
	"os"
	"os/signal"
	"syscall"

	"github.com/containers/gvisor-tap-vsock/pkg/transport"
)

func run() error {
	socket := flag.String("socket", "", "unix datagram socket to create for vfkit's virtio-net,unixSocketPath=")
	member := flag.String("member", "", "member ID written in each line of the record")
	recordPath := flag.String("record", "", "file to append the connection record to")
	recordBytes := flag.Int64("record-bytes", 50<<20, "size at which the record starts a new file")
	recordKeep := flag.Int("record-keep", 5, "number of record files to keep")
	denyFile := flag.String("deny-file", "", "file with further addresses or prefixes to refuse, one per line")
	maxConns := flag.Int64("max-conns", 4096, "connections open at once; more would use up the host's ports")
	flag.Parse()
	if *socket == "" || *member == "" || *recordPath == "" || *recordKeep < 1 || flag.NArg() > 0 {
		flag.Usage()
		os.Exit(2)
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	policy, err := NewPolicy(*denyFile)
	if err != nil {
		return err
	}
	record, err := OpenRecord(*recordPath, *member, *recordBytes, *recordKeep)
	if err != nil {
		return err
	}
	gateway, err := NewGateway(policy, record, *maxConns)
	if err != nil {
		return err
	}
	listener, err := transport.ListenUnixgram("unixgram://" + *socket)
	if err != nil {
		return err
	}
	defer os.Remove(*socket)
	go func() {
		<-ctx.Done()
		listener.Close()
	}()
	log.Printf("ready on %s", *socket)
	conn, err := transport.AcceptVfkit(listener)
	if err == nil {
		err = gateway.Serve(ctx, conn)
	}
	if ctx.Err() != nil {
		return nil
	}
	return err
}

func main() {
	if err := run(); err != nil {
		log.Fatal(err)
	}
}
