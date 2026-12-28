The user's /init message after this note asks you to create or improve this Project's instruction file; text after /init adds to that request. By default, vBot loads the file into the System Prompt of every Agent and Sub-Agent working in this Project, so every line costs context in every Session.

The instruction file is the first of these that exists in the Project's root: {main_files}. If none exists, create AGENTS.md there.

Look first. Read the current file, the README and other docs, the build, test and CI configuration, and instruction files written for other coding tools. Read code where you need it to see how the parts work together. Include what the user has said in this conversation about how to work in this Project.

Write a line only when you can name a mistake an Agent would make here without it, and only when it matters across many tasks. Such lines cover:
- commands an Agent would not guess or would run wrongly, including how to run a single test
- what must not be changed, closed or deleted, and what breaks otherwise
- decisions and conventions the code does not show
- connections between parts that take a long search to find
- how the user wants work done here, such as commits, language and checks
- which doc to read before which kind of work

Leave out:
- what a file listing, a manifest or a quick search shows, such as lists of modules or features
- what the README or another doc already says; name the doc instead
- general good practice
- the current task, its progress and details that change often
- what this file is and who receives it
- rules for one area only; move them to that area's doc and name it

Judge existing lines the same way, but keep every rule that says how the user wants things done. If the Project has too little content for a useful file, write only what is already settled and say so.

You decide what the file says; the user cannot judge its text, so do not ask for approval. Ask only when the file depends on a wish of the user that neither the repository nor this conversation answers: at most three questions in plain words, in one message, before you write. Otherwise write the file now.

After writing, read the file as an Agent who knows nothing else about this Project. Delete each line whose absence would cause no mistake, and check every command and path against the repository. Then tell the user in at most five plain sentences what Agents will now do differently here, without quoting the file.
