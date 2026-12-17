# Security

gitseismo reads git history locally and makes no network requests. It writes only the files you ask for (report, hooks, AGENTS.md block) and its cache in `.git/gitseismo/`.

If you find a security problem, for example a way for crafted file names or commit data to inject script into the HTML report, please open a private advisory at https://github.com/atg06/gitseismo/security/advisories/new instead of a public issue.
