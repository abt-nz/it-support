// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

// Command print prints every brand value, one NAME=value per line (used by the ldflags test).
package main

import (
	"fmt"

	"github.com/abt-nz/it-support/daemon/brand"
)

func main() {
	fmt.Printf("ProductName=%s\nDisplayName=%s\nServiceName=%s\nManufacturer=%s\nStateDirName=%s\nEnvPrefix=%s\nExeName=%s\nRegistryProduct=%s\nRegistryKey=%s\nPipePrefix=%s\n",
		brand.ProductName, brand.DisplayName, brand.ServiceName, brand.Manufacturer, brand.StateDirName, brand.EnvPrefix, brand.ExeName,
		brand.RegistrySubkey(), brand.RegistryKey(), brand.PipePrefix())
}
