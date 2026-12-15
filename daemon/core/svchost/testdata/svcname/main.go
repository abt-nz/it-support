// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package main

import (
	"fmt"

	"github.com/abt-nz/it-support/daemon/core/svchost"
)

func main() { fmt.Printf("%s|%s\n", svchost.ServiceName, svchost.DisplayName) }
