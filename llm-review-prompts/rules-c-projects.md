# LLM review rules — C projects without rules of their own

The LLM review reads this for every project written in C which has no
`.github/llm-review-rules.md`, like libubox, ubus, uci, netifd, procd, rpcd,
uhttpd and odhcpd. Most points stand for bugs which had to be fixed in one of
them. They say where to look: check the code before you claim something about
it, the repositories are checked out next to this one.

## Where the code runs

- Most of it is a daemon which runs as root for months. Something leaked per
  request, event or reload adds up.
- Routers have little RAM and flash. A large static buffer, memory which grows
  with the input of a client, and a new library dependency are worth a comment.
- Many targets are 32-bit, some are big-endian, and some trap on unaligned
  access. With musl, `time_t` and `off_t` have 64 bits everywhere, `long` and
  `size_t` do not. Check `printf()` formats, casts, multiplications, and
  pointers into packets which are cast to a larger type.

## Input nobody has checked yet

This is everything from the network, from a ubus client, from netlink and from
the environment of a hotplug event. Values from `/etc/config` are trusted, but
a wrong one must not crash a daemon.

- `blobmsg_parse()` leaves `NULL` in `tb[]` for what is missing or has another
  type. `blobmsg_get_u32()`, `blobmsg_get_bool()` and `blobmsg_data()` crash on
  that, `blobmsg_get_string()` returns `NULL`.
- The policy does not look into arrays and tables. Their elements need a check
  of their type before use, for example with `blobmsg_check_array()` or
  `blobmsg_parse_array()`.
- If a name occurs more than once, only the first one is used.
- Lengths and counts need a check before they are added, multiplied or
  subtracted, not after. Look for signed types, and for option lengths which
  are shorter than the fixed part of the option.
- `uloop_timeout_set()` takes milliseconds as `int`. Seconds from outside times
  1000 overflow it and fire the timer at once.
- Parsing a number needs an end pointer, a range check and an error for what is
  not accepted. `atoi()` has none of that.
- Recursion over nested messages needs a limit.
- Strings which end up in a path, a command, a generated config file or a
  header: look for `/`, `..`, line breaks and quotes.
- What can a client cause before it is authenticated? Count memory, open
  connections and CPU time.

## Lifetime

- Before a structure is freed, `uloop_timeout_cancel()`, `uloop_fd_delete()`
  and `uloop_process_delete()` are needed for everything embedded in it.
  `uloop_fd_delete()` comes before `close()`.
- A callback may free the object it was called for. After calling one, or a
  function which calls one, check that the object still exists.
- `list_for_each_entry_safe()` only survives the removal of the current entry.
  If the loop body can remove others, `safe_list` is needed.
- The key of an AVL node is a pointer. What it points to has to live as long as
  the node and must not change while it is in the tree. `avl_insert()` fails if
  the key exists and duplicates are not allowed, the new node leaks then.
- Adding to a `blob_buf` can move it, older pointers into it are invalid then.
  Many files share one static buffer: a function called between
  `blob_buf_init()` and sending must not use the same one.
- `calloc_a()` is one allocation, only its first pointer is freed.
- After `ubus_defer_request()`, every path has to end in exactly one
  `ubus_complete_deferred_request()`, including errors, timeouts and the
  disconnect of the client.
- Error paths leak file descriptors or close them twice. Descriptors which
  programs started later must not inherit need `O_CLOEXEC`.
- On reload, an option which was removed has to return to its default, and what
  the old configuration allocated or started has to go.

## Interfaces

- ubus methods, uci options, command line options and the output of tools are
  used by LuCI, by scripts in `openwrt/openwrt` and by packages. Search there
  before something is renamed, removed or gets another type.
- A changed structure or function in an installed header breaks the ABI of a
  library. Ask how the users get rebuilt.
- A new uci or command line option does nothing for users until the init script
  in `openwrt/openwrt` passes it on. Ask for the companion change if the PR
  does not mention one.

## Style, tests and commits

- The style is the one of the Linux kernel: tabs, and no braces around a single
  statement. Look at the rest of the file first.
- Look into `CMakeLists.txt` for the C standard before you suggest newer
  syntax. Most projects use `gnu99` and build with `-Werror`.
- Where tests exist, mostly in `tests/`, a fix of a parser and a new function of
  a library should come with one. Don't ask for tests in a project without any.
- Commit subjects start with the file or area, like `ubus: ` or `system-linux: `.
  A fix says in the message what goes wrong for the user and when.
