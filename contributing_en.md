# Contributor Guide

## Dev Container Development Environment

The repository provides a `.devcontainer` configuration. After installing Docker and the VS Code
[Dev Containers](https://marketplace.visualstudio.com/items?itemName=ms-vscode-remote.remote-containers)
extension, select **Dev Containers: Reopen in Container** in the repository directory to create a Python 3.11
development environment. When the container is created, the dependencies in `requirements.txt` are installed automatically, and MindIE Motor
is installed in editable mode.

This development container is suitable for code development, static checks, and unit tests that do not depend on Ascend hardware. Integration tests that require NPUs, CANN, or other
Ascend runtimes still need to run in the corresponding hardware environment.

## Contribution Workflow and Guidelines

- [Issue submission guide](https://gitcode.com/Ascend/community/blob/master/docs/contributor/issue-guide.md)
- [Community Issue workflow guidelines](https://gitcode.com/Ascend/community/blob/master/docs/contributor/issue-workflow-guidelines.md)
- [PR submission guide](https://gitcode.com/Ascend/community/blob/master/docs/contributor/pr-guide.md)
- [Ascend community developer testing contribution guide](https://gitcode.com/Ascend/community/blob/master/docs/contributor/developer-testing-guide.md)
- [Ascend open-source and third-party repository and branch naming guide](https://gitcode.com/Ascend/community/blob/master/docs/contributor/third-party-repo-branch-guide.md)
- [Ascend open-source and third-party software management guidelines](https://gitcode.com/Ascend/community/blob/master/docs/contributor/third-party-software-management-guide.md)
- [Community security design guidelines](https://gitcode.com/Ascend/community/blob/master/docs/contributor/security-design-guideline.md)
