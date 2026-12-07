import Com8Signing

def main : IO Unit := do
  for c in Com8.Signing.Cases.all do
    IO.println (Com8.Signing.Cases.line c)
