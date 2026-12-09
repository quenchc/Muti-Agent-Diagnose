// age-stream reads a framed passphrase from a private pipe and streams age v1 data.
package main

import (
	"bufio"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"os"

	"filippo.io/age"
)

func run(args []string, input io.Reader, output io.Writer) error {
	if !(len(args) == 1 && args[0] == "encrypt" || len(args) == 2 && args[0] == "decrypt") {
		return errors.New("expected encrypt or decrypt FILE")
	}
	stream := bufio.NewReader(input)
	var size uint32
	if err := binary.Read(stream, binary.BigEndian, &size); err != nil || size == 0 || size > 4096 {
		return errors.New("invalid passphrase input")
	}
	passphrase := make([]byte, size)
	defer clear(passphrase)
	if _, err := io.ReadFull(stream, passphrase); err != nil {
		return errors.New("incomplete passphrase input")
	}
	if args[0] == "encrypt" {
		recipient, err := age.NewScryptRecipient(string(passphrase))
		if err != nil {
			return err
		}
		writer, err := age.Encrypt(output, recipient)
		if err != nil {
			return err
		}
		if _, err = io.Copy(writer, stream); err != nil {
			return err
		}
		return writer.Close()
	}
	identity, err := age.NewScryptIdentity(string(passphrase))
	if err != nil {
		return err
	}
	file, err := os.Open(args[1])
	if err != nil {
		return err
	}
	defer file.Close()
	reader, err := age.Decrypt(file, identity)
	if err != nil {
		return err
	}
	_, err = io.Copy(output, reader)
	return err
}

func main() {
	if err := run(os.Args[1:], os.Stdin, os.Stdout); err != nil {
		fmt.Fprintln(os.Stderr, "age stream failed")
		os.Exit(1)
	}
}
