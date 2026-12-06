import Lake
open Lake DSL

package com8Signing

@[default_target]
lean_lib Com8Signing

lean_exe «export-cases» where
  root := `Export
