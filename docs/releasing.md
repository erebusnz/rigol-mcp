# Publishing a release

## Set up PyPI Trusted Publishing

For the first release, register a pending GitHub Actions publisher for the project in your PyPI account. Use these values in the PyPI form. [PyPI setup instructions](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/)

| Field | Value |
|---|---|
| PyPI project | `rigol-mcp` |
| GitHub owner | `erebusnz` |
| Repository | `rigol-mcp` |
| Workflow filename | `release.yml` |
| Environment | `pypi` |

Create the matching `pypi` environment in the GitHub repository settings and allow deployment from release tags matching `v*`. The publishing job exchanges its GitHub identity for a short-lived PyPI credential.

## Publish a version

1. Set the version in `pyproject.toml`, refresh `uv.lock` with `uv lock`, and update the pinned installation examples. Write the GitHub Release notes in `docs/releases/<version>.md`.
2. Merge the preparation PR after CI and the release build pass. From the intended commit on `main`, tag and publish the version declared in `pyproject.toml`.

   ```sh
   release_version=$(uv version --short)
   git tag -a "v$release_version" -m "rigol-mcp $release_version"
   git push origin "refs/tags/v$release_version"
   ```

3. The [release workflow](../.github/workflows/release.yml) checks the tag, runs the offline suite, builds the wheel and source archive, and exercises the installed MCP server. It publishes those files to PyPI and attaches the same files to the GitHub Release. To retry a failed publishing job, choose **Re-run failed jobs** on that run to reuse its artifacts.
4. Verify the public install with the pinned `uvx` command in [the README](../README.md#installation). Connect an MCP client, confirm the server reports the release version, and check the displayed points on an enabled channel with `get_waveform(return_points=true)`.
