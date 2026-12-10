# KV v2 mount "secret". This identity can read only this application's secrets.
path "secret/data/family/auth" {
  capabilities = ["read"]
}
path "secret/data/family/database" {
  capabilities = ["read"]
}
