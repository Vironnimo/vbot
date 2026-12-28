Please analyze this codebase and create an AGENTS.md file, which will be given to future Agents to operate in this repository.

What to add:
1. Commands that will be commonly used, such as how to build, lint, and run tests. Include the necessary commands to develop in this codebase, such as how to run a single test.
2. High-level code architecture and structure so that future Agents can be productive more quickly. Focus on the "big picture" architecture that requires reading multiple files to understand.
3. What this project is, in one or two sentences at the top.
4. How the user wants work done here, from the existing file and this conversation. Never drop such a rule when you rewrite the file.

Usage notes:
- If there's already an instruction file, improve it. vBot uses the first of these that exists in the Project's root: {main_files}.
- When you make the initial AGENTS.md, do not repeat yourself and do not include obvious instructions like "Provide helpful error messages to users", "Write unit tests for all new utilities", "Never include sensitive information (API keys, tokens) in code or commits".
- Avoid listing every component or file structure that can be easily discovered.
- Don't include generic development practices.
- If there are Cursor rules (in .cursor/rules/ or .cursorrules) or Copilot rules (in .github/copilot-instructions.md), make sure to include the important parts.
- If there is a README.md, make sure to include the important parts.
- Do not make up information such as "Common Development Tasks", "Tips for Development", "Support and Documentation" unless this is expressly included in other files that you read.
- Be sure to prefix the file with the following text:

```
# AGENTS.md

This file provides guidance to Agents when working with code in this repository.
```

The user's /init message follows this note. Text after /init is an additional instruction from the user.
