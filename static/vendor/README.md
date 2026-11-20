# Local QR scanner assets

The minified scanner and worker are the unmodified distribution of qr-scanner 1.4.2 from [Nimiq](https://github.com/nimiq/qr-scanner). Its [MIT licence](LICENSE) is included. Exact resolution is in [package-lock.json](../../package-lock.json).

The browser loads these assets from the application rather than a CDN. When updating the scanner, copy qr-scanner.min.js, qr-scanner-worker.min.js and LICENSE from the installed package, then update the version here and the npm lockfile. Keep the upstream files and licence intact.
