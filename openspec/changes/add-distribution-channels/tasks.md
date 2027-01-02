## 1. Channels
- [x] 1.1 Homebrew tap with formula; release job bumps it (`datenoio/homebrew-tap` tests the
      formula on macOS; the 2.1.0 release job updated it on 2027-01-01)
- [x] 1.2 Dockerfile (slim and full), GHCR publishing, smoke test in release
- [ ] 1.3 conda-forge feedstock and maintainer setup (recipe in `packaging/conda/meta.yaml`;
      blocked until iterabledata and qddate have conda-forge feedstocks)
- [x] 1.4 arm64 container images, built and smoke-tested on arm64 runners; one tag for both
      architectures

## 2. Docs
- [x] 2.1 Installation page and README updated with all channels
