# Contributing

## Sending a pull request

1. Fork the repository and create a branch from `main`.
2. Make a focused change; keep the description of the pull request clear about what and why.
3. Run the tests for the parts you touched (below). Pull requests are also checked by GitHub Actions (`pr.yml`).
4. Every source file carries the licence header (two lines, in the file's comment syntax):
   `SPDX-License-Identifier: AGPL-3.0-only` and `Copyright (c) 2026 Andrei Shvechkov`. Check with
   `tools/ci/check-spdx.sh`; CI fails when a header is missing.
5. Open the pull request against `main`.

## Tests

```sh
pip install -e './server[test]'                                 # test dependencies for the relay
python -m pytest server/tests                                   # relay (needs ffmpeg for the recorder tests)
(cd daemon && go test ./... && GOOS=windows go build ./...)    # daemon
npm ci && tools/ci/viewer-tests.sh                              # viewer (jsdom from the root package.json)
tools/ci/check-spdx.sh                                          # licence headers
tools/ci/test-check-spdx.sh                                     # tests of that check
```

## Contributor License Agreement

A [CLA](CLA.md) is required before a contribution can be merged. When you open a pull request, the CLA Assistant bot
comments on it; follow its link and sign once with your GitHub account. You keep the copyright of your contribution
and grant the license described in the CLA. Vulnerabilities are not reported through pull requests: see
[SECURITY.md](SECURITY.md).

By contributing you also agree that your contribution is distributed under the project's license, `AGPL-3.0-only`.
