// bridge LISTEN DIAL COMMAND... forwards connections from LISTEN to DIAL in the background,
// then becomes COMMAND. An address is a Unix socket path or a loopback host:port.
//
// bridge - DIAL connects standard input and output to DIAL, for one connection.
package main

import (
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"strings"
	"syscall"
)

func network(address string) string {
	if strings.HasPrefix(address, "/") {
		return "unix"
	}
	return "tcp"
}

func check(err error) {
	if err != nil {
		fmt.Fprintln(os.Stderr, "nuthouse bridge:", err)
		os.Exit(127)
	}
}

type half interface{ CloseWrite() error }

func pipe(to, from net.Conn) {
	io.Copy(to, from)
	to.(half).CloseWrite()
}

func serve(listener net.Listener, dial string) {
	for {
		client, err := listener.Accept()
		check(err)
		go func() {
			defer client.Close()
			upstream, err := net.Dial(network(dial), dial)
			if err != nil {
				return
			}
			defer upstream.Close()
			go pipe(upstream, client)
			pipe(client, upstream)
		}()
	}
}

func main() {
	listen, dial := os.Args[1], os.Args[2]
	if listen == "-" {
		upstream, err := net.Dial(network(dial), dial)
		check(err)
		go func() {
			io.Copy(upstream, os.Stdin)
			upstream.(half).CloseWrite()
		}()
		io.Copy(os.Stdout, upstream)
		return
	}
	if len(os.Args) == 3 { // the background half, which inherits the listener
		listener, err := net.FileListener(os.NewFile(3, "listener"))
		check(err)
		serve(listener, dial)
	}
	if network(listen) == "unix" {
		os.Remove(listen)
	}
	listener, err := net.Listen(network(listen), listen)
	check(err)
	var file *os.File
	if unix, ok := listener.(*net.UnixListener); ok {
		check(os.Chmod(listen, 0o666))
		file, err = unix.File()
	} else {
		file, err = listener.(*net.TCPListener).File()
	}
	check(err)
	self := exec.Command("/proc/self/exe", listen, dial)
	self.ExtraFiles = []*os.File{file}
	self.SysProcAttr = &syscall.SysProcAttr{Setsid: true} // Ctrl-C is for COMMAND only
	check(self.Start())
	path, err := exec.LookPath(os.Args[3])
	check(err)
	check(syscall.Exec(path, os.Args[3:], os.Environ()))
}
