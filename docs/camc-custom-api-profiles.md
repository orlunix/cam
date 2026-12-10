# Custom API profiles

Custom profiles use the same native-endpoint contract as curated profiles.
New API runs connect directly by default; `--proxy` enables the existing
loopback proxy. Neither mode translates between endpoint families.

```json
{
  "providers": {
    "my-provider": {
      "display_name": "My provider",
      "base_url": "https://api.example.com",
      "auth_key": "my_provider",
      "env_names": ["MY_PROVIDER_TOKEN"],
      "token_file": "~/.my_tokens.yaml",
      "catalog_path": "/v1/models"
    }
  },
  "apis": {
    "my-model": {
      "provider": "my-provider",
      "model": "vendor/my-model",
      "available_endpoints": ["messages"],
      "enabled": true,
      "allow_run": true
    }
  }
}
```

Use `token_key` only when the key inside `token_file` is not the provider's
`auth_key`. Claude profiles must advertise `messages`; Codex profiles must
advertise `responses`. Endpoint and URL suffix details are JSON-owned through
`tool_supported_endpoints` and `tool_base_url_suf`, not adapter TOML.

An existing key in `~/.my_tokens.yaml` needs no extra secret file or manual
export. For example, the provider `build_gateway` uses `auth_key: build_gateway`
and `token_file: ~/.my_tokens.yaml` to read that named entry with the ordinary
token resolver. Keep only references in the provider configuration. Register
separate profiles when the same model is available on multiple providers, and
add each profile to its compatible `tool_supported_apis` lists. Model context
and output limits must be configured from verified endpoint metadata; a
provider's catalog presence alone does not establish successful inference.

Validate with:

```text
camc api check --provider my-provider
camc api list --all
camc run -t claude --api my-model
```

The curated profiles are the supported production path. A custom profile must
set `allow_run: true` explicitly and remains subject to native endpoint and
token validation.
