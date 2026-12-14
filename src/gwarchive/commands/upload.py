"""push and offload -- deliberately NOT merged.

They are ~74% identical by line (86 of 116/139 code lines match in order,
ratio 0.67 by difflib; the AGENTS.md note saying ~33 lines predates the
compressed-transfer work). Merging puts the local-delete loop inside a
function push also calls, gated on a flag -- and a flag is a thing that can be
wrong. Today push CANNOT delete local files, because push's source contains no
delete. That structural impossibility is worth more than the duplication, and
keeping both bodies in one file is what lets a reader diff them by eye.

offload writes its tombstone BEFORE deleting anything, so an interrupted
offload reads as offloaded-with-leftovers rather than a silently emptied
folder."""

import shlex
import tempfile
from pathlib import Path

import typer

from gwarchive import __version__, clock, external, tarball
from gwarchive.external import (
    RCLONE_EXCLUDES,
    get_remotes,
    rclone_or_die,
    refuse_archive_remote,
    remote_folder_target,
    tail,
)
from gwarchive.naming import (
    TOMBSTONE_NAME,
    folder_descriptor,
    folder_prefix,
)
from gwarchive.options import (
    AsJsonSync,
    BasePath,
    DryRun,
    ForceGit,
    Keep,
    NoCompressPush,
    NoGit,
    PushRemotes,
    Selector,
    Wip,
    Yes,
    app,
)
from gwarchive.output import (
    caption,
    confirm_destructive,
    die,
    emit_json,
    note,
    ok,
    plural,
    program,
    refuse_unanswerable_prompt,
    remote_message,
    symbol,
    warn,
)
from gwarchive.paths import (
    compute_folder_stats,
    display,
)
from gwarchive.sync import (
    carry_remotes,
    compress_default,
    confirm_force_git,
    delete_archived_contents,
    ensure_scratch_space,
    git_batch_summary,
    git_preflight,
    git_refusal,
    git_repo_lines,
    git_row,
    git_setup,
    git_step,
    git_summary_lines,
    keep_default,
    offload_summary,
    require_tombstone,
    resolve_sync_targets,
    snapshot_manifest,
    stage_archive,
    warn_unattended,
    wip_bytes,
)
from gwarchive.tarball import (
    prune_versions,
    record_version,
    remote_archive_object,
    unsupported_members,
    verify_archive,
    would_prune,
)
from gwarchive.tombstone import (
    get_recorded_remotes,
    is_offloaded,
    write_tombstone,
)


def _unsupported_member_report(folder: Path, base_path: Path, bad: list[Path]) -> str:
    """One line naming up to 10 symlinks/special files, for a warning or a refusal."""
    shown = display(folder, base_path)
    sample = ", ".join(str(p.relative_to(folder)) for p in bad[:10])
    more = f" (+{len(bad) - 10} more)" if len(bad) > 10 else ""
    return f"{shown}: {sample}{more}"


def _listing(names: list[str]) -> str:
    """Up to five names, then how many more there are."""
    more = f" (+{len(names) - 5} more)" if len(names) > 5 else ""
    return ", ".join(names[:5]) + more


@app.command()
def push(
    selector: Selector,
    remote: PushRemotes = None,
    no_compress: NoCompressPush = False,
    keep: Keep = None,
    no_git: NoGit = False,
    wip: Wip = False,
    force_git: ForceGit = False,
    yes: Yes = False,
    dry_run: DryRun = False,
    as_json: AsJsonSync = False,
    *,
    base_path: BasePath,
) -> None:
    """Push folder(s) to remote storage without deleting local copies.

    When $GWARCHIVE_GITEA_URL is set, also pushes the folder's git repositories
    to that server; --dry-run is then the git server's status view.
    """
    retry = f"{program()} push {shlex.quote(selector)}"
    remotes = get_remotes(remote, "push")
    refuse_archive_remote(remotes, base_path, "push")
    targets = resolve_sync_targets(selector, base_path, "push")
    cfg = git_setup(no_git=no_git, force_git=force_git, yes=yes, as_json=as_json, retry=retry)
    # `codec` doubles as the compress flag: pick_codec never returns "".
    codec = tarball.pick_codec() if compress_default() and not no_compress else ""

    # Offloaded folders hold nothing to push; the loop skips or refuses them.
    run = (
        git_preflight(
            cfg,
            [(c, f) for c, f in targets if not is_offloaded(f)],
            wip=wip,
            force_git=force_git,
            as_json=as_json,
            offload=False,
        )
        if cfg
        else None
    )
    confirm_force_git(run, yes=yes, dry_run=dry_run)

    results: list[dict[str, object]] = []
    hard_exit = False

    for cat_name, folder in targets:
        existing_meta = require_tombstone(folder, base_path)
        offloaded = bool(existing_meta.get("offloaded_at"))
        size, file_count = compute_folder_stats(folder)

        if offloaded:
            shown = display(folder, base_path)
            if file_count:
                # "Already on the remote" would be false here: either this was
                # pulled and then edited, or an earlier offload's delete step
                # was interrupted and these are its leftovers. Either way the
                # remote does not have what is on disk right now. Fewer files
                # than were offloaded points at leftovers, where --keep-local
                # would make a partial copy the live one -- so the hint differs.
                recorded = existing_meta.get("file_count")
                partial = isinstance(recorded, int) and file_count < recorded
                ref = folder_prefix(folder.name) or shown
                restore = f"{program()} restore {shlex.quote(ref)}" + ("" if partial else " --keep-local")
                fix = restore + (
                    "   # fewer files than were offloaded: fetch the archive"
                    if partial
                    else "   # keep these files as the live copy"
                )
                if len(targets) > 1:
                    # What to do here is the user's call, and one folder's call
                    # must not stop the rest of the category being backed up.
                    warn(
                        f"{shown}: skipped -- offloaded, but holds {plural(file_count, 'local file')} "
                        f"not reflected on the remote; {restore}"
                    )
                    hard_exit = True
                    results.append(
                        {
                            "folder": shown,
                            "prefix": folder_prefix(folder.name),
                            "category": cat_name,
                            "skipped": "leftovers",
                            "git": None,
                            "dry_run": dry_run,
                        }
                    )
                    continue
                raise die(
                    f"{shown} is offloaded but holds {plural(file_count, 'local file')} not reflected "
                    "on the remote.\n"
                    "Either it was pulled and then edited, or an earlier offload's delete step was "
                    "interrupted and these are its leftovers.",
                    fix=fix,
                )
            # A clean tombstone has no local bytes to back up. Pushing it would
            # also overwrite the recorded size/file_count with zeros.
            if not as_json:
                caption(f"Skipped {shown} -- offloaded, already on the remote")
            results.append(
                {
                    "folder": shown,
                    "prefix": folder_prefix(folder.name),
                    "category": cat_name,
                    "skipped": "offloaded",
                    "git": None,
                    "dry_run": dry_run,
                }
            )
            continue

        # 0 local files with a version on record is the state a push that
        # overwrote an offload's tombstone leaves behind. Recording it here
        # would replace the version index with nothing, and --keep 1 would
        # then prune the object the index named.
        arch = existing_meta.get("archive")
        if not file_count and isinstance(arch, dict) and arch.get("versions"):
            shown = display(folder, base_path)
            if len(targets) == 1:
                raise die(
                    f"{shown} holds no local files, but its tombstone records a version on the remote.",
                    fix=f"{program()} restore {shlex.quote(folder_prefix(folder.name) or shown)}",
                )
            warn(f"{shown}: skipped -- no local files, but its tombstone records a version on the remote")
            results.append(
                {
                    "folder": shown,
                    "prefix": folder_prefix(folder.name),
                    "category": cat_name,
                    "skipped": "empty",
                    "git": None,
                    "dry_run": dry_run,
                }
            )
            continue

        bad_links = unsupported_members(folder)
        if bad_links:
            warn(f"won't round-trip through push: {_unsupported_member_report(folder, base_path, bad_links)}")

        pfx = folder_prefix(folder.name) or ""
        desc = folder_descriptor(folder.name) or ""
        was_loose = not isinstance(existing_meta.get("archive"), dict)
        prior_arch = existing_meta.get("archive")
        retain = keep_default(keep, prior_arch if isinstance(prior_arch, dict) else None)

        prev_remotes = get_recorded_remotes(existing_meta)
        all_remotes = carry_remotes(prev_remotes, folder, base_path)

        # The git step goes before the copy, so the copy's .git holds the
        # stored name and the --wip objects. Then re-measure, since those were
        # just written; then record what reached the server, alone, so an
        # rclone failure below cannot lose it.
        git_record = None if dry_run else git_step(run, folder, existing_meta, as_json=as_json)
        if git_record is not None:
            size, file_count = compute_folder_stats(folder)
            # The git step can run for minutes. A second shell that offloaded
            # the folder in it owns the tombstone, offloaded_at and version
            # index; writing our pre-git copy back would drop all three.
            if not is_offloaded(folder):
                write_tombstone(folder, {**existing_meta, "git": git_record})

        meta: dict[str, object] = {
            **existing_meta,
            "prefix": pfx,
            "descriptor": desc,
            "category": cat_name,
            "remotes": all_remotes,
            "size": size,
            "file_count": file_count,
            "last_pushed_at": clock.now_stamp(),
            "tool_version": __version__,
        }
        # A --no-compress push must clear any archive block: leave it and the
        # next restore fetches an object this push never refreshed, silently
        # restoring stale content.
        if not codec:
            meta.pop("archive", None)
        if git_record is not None:
            meta["git"] = git_record

        dests: list[str] = []
        pruned = 0
        skip: str | None = None

        with tempfile.TemporaryDirectory(prefix="gwarchive-") as tmp:
            staged: Path | None = None
            entry: dict[str, object] | None = None
            if codec and not dry_run:
                staged, entry = stage_archive(folder, Path(tmp), codec, as_json=as_json)
                meta["archive"] = record_version(existing_meta, entry, codec, retain)

            for rem in remotes:
                dest = remote_folder_target(rem, cat_name, folder.name)
                dests.append(dest)
                if not dry_run:
                    if staged is not None:
                        args = ["copyto", str(staged), remote_archive_object(dest, staged.name)]
                    else:
                        # Empty directories are part of what was archived;
                        # without this rclone's mirror drops them silently.
                        args = ["copy", str(folder), dest, "--create-empty-src-dirs", *RCLONE_EXCLUDES]
                    rclone_or_die(
                        args,
                        f"push {folder.name} to {dest}",
                        status=None if as_json else f"Pushing {folder.name} {symbol('transfer')} {rem}",
                        fix=f"rclone lsd {rem}",
                    )
                # Remove-then-append: a remote this folder already used must
                # end up LAST, because resolve_fetch_source reads the last
                # usable entry as the newest copy.
                if dest in all_remotes:
                    all_remotes.remove(dest)
                all_remotes.append(dest)
                if not dry_run:
                    if entry is not None:
                        # Only the remotes THIS version actually reached, not
                        # every remote the folder has ever used -- see
                        # tarball.prune_versions.
                        raw = entry.get("remotes")
                        version_remotes = raw if isinstance(raw, list) else []
                        if dest not in version_remotes:
                            version_remotes.append(dest)
                        entry["remotes"] = version_remotes
                    # Record each successful copy immediately so a later
                    # remote's failure doesn't lose the record of this one.
                    # Reassigned rather than relied on: `meta["remotes"]` and
                    # `all_remotes` were the same list object, so this write
                    # only persisted the append by accident.
                    meta["remotes"] = all_remotes
                    if is_offloaded(folder):
                        break
                    write_tombstone(folder, meta)

        raced = not dry_run and is_offloaded(folder)

        if dry_run:
            pruned = (
                would_prune(existing_meta, dests, all_remotes, retain, pfx or folder.name) if codec else 0
            )
        elif not raced:
            # Pruned once every remote holds the new object: a failure above
            # raises before this line, so nothing old is removed until the new
            # copy exists everywhere it was asked to go.
            arch = meta.get("archive")
            if codec and isinstance(arch, dict):
                pruned = prune_versions(arch, all_remotes, retain, pfx or folder.name)

        # The copy and the prune above both take time; this is the last chance
        # to notice a second offload took the folder before our meta is written.
        if not raced and not dry_run:
            raced = is_offloaded(folder)

        git = git_row(run, folder, dry_run=dry_run)
        if raced:
            # The other run's tombstone carries the offloaded_at and the index
            # its delete step already acted on. Leave it alone.
            skip = "offloaded-during-push"
            hard_exit = True
            warn(
                f"{display(folder, base_path)}: offloaded by another process during the push; "
                "its tombstone was left alone"
            )
        elif dry_run:
            if not as_json:
                note(remote_message("Would push", display(folder, base_path), dests, git))
                if codec:
                    caption(f"Would compress {file_count} file(s) into one {codec} object")
                if pruned:
                    caption(f"Would remove {plural(pruned, 'older copy', 'older copies')}")
        else:
            write_tombstone(folder, meta)
            if not as_json:
                ok(remote_message("Pushed", display(folder, base_path), dests, git))
                if codec and was_loose and prev_remotes:
                    caption(
                        f"The pre-archive per-file copy is still on the remote under "
                        f"{cat_name}/{folder.name}/ -- rclone purge it to reclaim the space"
                    )
                if pruned:
                    caption(f"Removed {plural(pruned, 'older copy', 'older copies')}")
        git_repo_lines(run, folder, retry=retry, dry_run=dry_run, as_json=as_json)

        results.append(
            {
                "folder": display(folder, base_path),
                "prefix": pfx,
                "category": cat_name,
                "size": size,
                "file_count": file_count,
                "remotes": all_remotes,
                "archive": meta.get("archive"),
                "pruned": pruned,
                "git": run.folder_json(folder) if run else None,
                "dry_run": dry_run,
                **({"skipped": skip} if skip else {}),
            }
        )

    if not as_json:
        git_batch_summary(run, dry_run=dry_run)
    if as_json:
        emit_json(results)
    # Soft in push: everything above went ahead, and this is the one signal.
    # Not die(), which would skip the JSON document.
    if hard_exit or (run is not None and run.failed()):
        raise typer.Exit(1)


@app.command()
def offload(
    selector: Selector,
    remote: PushRemotes = None,
    no_compress: NoCompressPush = False,
    keep: Keep = None,
    no_git: NoGit = False,
    wip: Wip = False,
    force_git: ForceGit = False,
    yes: Yes = False,
    dry_run: DryRun = False,
    as_json: AsJsonSync = False,
    *,
    base_path: BasePath,
) -> None:
    """Offload folder(s) to remote storage, deleting local files and leaving a tombstone.

    When $GWARCHIVE_GITEA_URL is set, also pushes the folder's git repositories
    to that server, and deletes only once every destination succeeded.
    """
    retry = f"{program()} offload {shlex.quote(selector)}"
    remotes = get_remotes(remote, "offload")
    refuse_archive_remote(remotes, base_path, "offload")
    targets = resolve_sync_targets(selector, base_path, "offload")
    cfg = git_setup(no_git=no_git, force_git=force_git, yes=yes, as_json=as_json, retry=retry)
    # `codec` doubles as the compress flag: pick_codec never returns "".
    codec = tarball.pick_codec() if compress_default() and not no_compress else ""
    single_target = len(targets) == 1

    # Every tombstone is read once, up front: corrupt must stop the whole run
    # before the confirmation prompt, not partway through a batch that has
    # already deleted some folders' local files.
    states: list[tuple[str, Path, dict[str, object], bool, int, int]] = []
    for cat_name, folder in targets:
        existing_meta = require_tombstone(folder, base_path)
        offloaded = bool(existing_meta.get("offloaded_at"))
        size, file_count = compute_folder_stats(folder)
        states.append((cat_name, folder, existing_meta, offloaded, size, file_count))

    # A whole-category offload skips folders that are already parked, so an
    # interrupted batch can be re-run. Naming one folder explicitly still fails
    # loudly -- the user asked for something that cannot happen.
    already = [(cat, folder) for cat, folder, _meta, offloaded, _size, _count in states if offloaded]
    if already:
        if single_target and not dry_run:
            _, lone = already[0]
            ref = folder_prefix(lone.name) or display(lone, base_path)
            raise die(
                f"{display(lone, base_path)} is already offloaded.",
                fix=f"{program()} restore {shlex.quote(ref)}",
            )
        for _, folder in already:
            if not as_json:
                caption(f"Skipped {display(folder, base_path)} -- already offloaded")
        states = [s for s in states if not s[3]]
        if not states:
            if as_json:
                emit_json([])
            else:
                ok("Nothing to offload -- every folder is already offloaded.")
            return

    # A folder holding nothing but reserved metadata has nothing to archive.
    empty = [(cat, folder) for cat, folder, _meta, _off, _size, count in states if count == 0]
    if empty:
        if single_target:
            lone_folder = empty[0][1]
            shown = display(lone_folder, base_path)
            raise die(
                f"{shown} holds no files to offload.",
                fix=f"{program()} find {shlex.quote(folder_prefix(lone_folder.name) or shown)}",
            )
        for _, folder in empty:
            if not as_json:
                caption(f"Skipped {display(folder, base_path)} -- nothing to offload")
        states = [s for s in states if s[5] != 0]
        if not states:
            if as_json:
                emit_json([])
            else:
                ok("Nothing to offload -- every folder is empty or already offloaded.")
            return

    # Symlinks, fifos, sockets and device nodes cannot round-trip through the
    # archive, or through a --no-compress rclone copy either. Refused before
    # any staging or prompt -- offload is the command that deletes the
    # originals, so this is the last chance to say so.
    offending = []
    for _cat, folder, _meta, _off, _size, _count in states:
        bad = unsupported_members(folder)
        if bad:
            offending.append(_unsupported_member_report(folder, base_path, bad))
    if offending:
        raise die(
            "Cannot offload -- symlink(s) or special file(s) would not round-trip through the "
            "archive:\n" + "\n".join(offending),
            fix="Replace them with real copies (cp -L) or remove them, then retry.",
        )

    measured: list[tuple[str, Path, int, int]] = [
        (cat, folder, size, count) for cat, folder, _meta, _off, size, count in states
    ]

    # Read-only, and the whole batch is refused on any refusal or error: this
    # is the command that deletes, and a repository would otherwise be deleted
    # locally in a state the user hasn't reviewed.
    run = None
    if cfg:
        run = git_preflight(
            cfg,
            [(cat, folder) for cat, folder, *_ in states],
            wip=wip,
            force_git=force_git,
            as_json=as_json,
            offload=True,
        )
        if run.failed():
            raise git_refusal(run, retry)

    # Folders are staged one at a time, so the largest of them is the
    # requirement; --wip first writes its objects into the folder's .git.
    # 512 per file: the tar header alone, so a tree of empty files still needs room.
    scratch = max(
        (size + 512 * count + wip_bytes(run, folder) for _, folder, size, count in measured),
        default=0,
    )
    if codec:
        # Checked before the prompt: the scratch cost is part of what the user
        # is agreeing to. Also in a dry run, which must not predict the success
        # the real run refuses.
        ensure_scratch_space(scratch, Path(tempfile.gettempdir()))

    if as_json and not yes:
        raise refuse_unanswerable_prompt("offload asks before deleting local files", retry)

    if not dry_run:
        summary = offload_summary(
            measured, remotes, base_path, codec, scratch=scratch, git_lines=git_summary_lines(run)
        )
        if not confirm_destructive(summary, "Proceed with offload?", yes=yes):
            raise die("Offload cancelled")
        warn_unattended(run, yes=yes)

    results: list[dict[str, object]] = []
    hard_exit = False

    for cat_name, folder, existing_meta, _offloaded, size, file_count in states:
        if not dry_run:
            # Another shell may have offloaded this folder while this one sat
            # at the prompt or worked on an earlier one. Its tombstone is then
            # the only local file left and holds that run's versions: packing
            # the leftover would record a 0-member archive over them.
            existing_meta = require_tombstone(folder, base_path)
            if existing_meta.get("offloaded_at"):
                if not as_json:
                    caption(f"Skipped {display(folder, base_path)} -- already offloaded")
                continue
            size, file_count = compute_folder_stats(folder)
            if file_count == 0:
                if not as_json:
                    caption(f"Skipped {display(folder, base_path)} -- nothing to offload")
                continue
            # The check above ran before the confirmation prompt, which is a
            # long wait. A symlink or fifo made in that window is skipped by
            # rclone under --no-compress and then deleted with everything else.
            bad_links = unsupported_members(folder)
            if bad_links:
                warn(
                    f"skipped {_unsupported_member_report(folder, base_path, bad_links)} -- a symlink "
                    "or special file appeared after the check and would not survive the offload"
                )
                results.append(
                    {
                        "folder": display(folder, base_path),
                        "prefix": folder_prefix(folder.name) or "",
                        "category": cat_name,
                        "size": size,
                        "file_count": file_count,
                        "remotes": carry_remotes(get_recorded_remotes(existing_meta), folder, base_path),
                        "archive": existing_meta.get("archive"),
                        "pruned": 0,
                        "leftover": [],
                        "offloaded": False,
                        "git": run.folder_json(folder) if run else None,
                        "dry_run": dry_run,
                        "skipped": "unsupported",
                    }
                )
                hard_exit = True
                continue

        pfx = folder_prefix(folder.name) or ""
        desc = folder_descriptor(folder.name) or ""
        prior_arch = existing_meta.get("archive")
        retain = keep_default(keep, prior_arch if isinstance(prior_arch, dict) else None)

        prev_remotes = get_recorded_remotes(existing_meta)
        all_remotes = carry_remotes(prev_remotes, folder, base_path)

        # Every local git write lands here, BEFORE snapshot_manifest: one made
        # after it would be left behind by the delete as a leftover.
        git_record = None if dry_run else git_step(run, folder, existing_meta, as_json=as_json)
        if git_record is not None:
            size, file_count = compute_folder_stats(folder)
            # Same window as push: an offload that finished during the git step
            # owns the tombstone, offloaded_at and version index.
            if not is_offloaded(folder):
                write_tombstone(folder, {**existing_meta, "git": git_record})
        fg = run.folders.get(folder) if run else None
        git_ok = fg is None or not fg.failed()

        meta: dict[str, object] = {
            **existing_meta,
            "prefix": pfx,
            "descriptor": desc,
            "category": cat_name,
            "remotes": all_remotes,
            "size": size,
            "file_count": file_count,
            "tool_version": __version__,
        }
        if not codec:
            meta.pop("archive", None)
        if git_record is not None:
            meta["git"] = git_record

        dests: list[str] = []
        pruned = 0
        skip: str | None = None
        leftover: list[str] = []
        # Taken before packing or copying -- which can take a while -- so
        # anything created or changed in between is never deleted sight
        # unseen. See sync.delete_archived_contents.
        manifest = snapshot_manifest(folder) if not dry_run else {}

        with tempfile.TemporaryDirectory(prefix="gwarchive-") as tmp:
            staged: Path | None = None
            entry: dict[str, object] | None = None
            if codec and not dry_run:
                staged, entry = stage_archive(folder, Path(tmp), codec, as_json=as_json)
                # Read the archive back before a single local byte is deleted.
                # This is the one command that destroys the originals, so a
                # silently truncated archive would be data loss; push keeps the
                # local copy and skips the pass.
                verify_archive(staged, codec, int(str(entry["member_count"])))
                meta["archive"] = record_version(existing_meta, entry, codec, retain)

            for rem in remotes:
                dest = remote_folder_target(rem, cat_name, folder.name)
                dests.append(dest)
                if not dry_run:
                    if staged is not None:
                        args = ["copyto", str(staged), remote_archive_object(dest, staged.name)]
                    else:
                        # Empty directories are part of what was archived;
                        # without this rclone's mirror drops them silently.
                        args = ["copy", str(folder), dest, "--create-empty-src-dirs", *RCLONE_EXCLUDES]
                    rclone_or_die(
                        args,
                        f"offload {folder.name} to {dest}",
                        status=None if as_json else f"Offloading {folder.name} {symbol('transfer')} {rem}",
                        fix=f"rclone lsd {rem}",
                    )
                # Remove-then-append: a remote this folder already used must
                # end up LAST, because resolve_fetch_source reads the last
                # usable entry as the newest copy.
                if dest in all_remotes:
                    all_remotes.remove(dest)
                all_remotes.append(dest)
                if not dry_run:
                    if entry is not None:
                        raw = entry.get("remotes")
                        version_remotes = raw if isinstance(raw, list) else []
                        if dest not in version_remotes:
                            version_remotes.append(dest)
                        entry["remotes"] = version_remotes
                    # Record each successful copy immediately: if a later remote
                    # fails, the tombstone still knows where the data already is.
                    meta["remotes"] = all_remotes
                    if is_offloaded(folder):
                        break
                    write_tombstone(folder, meta)
                    # The mirror excludes the tombstone, so a destination that
                    # lists it is the source folder itself -- an alias or
                    # type=local remote the up-front guard cannot resolve.
                    proc = external.run_rclone(
                        ["lsf", "--max-depth", "1", "--files-only", dest], capture_output=True
                    )
                    # Compressed objects land beside `dest`, so a fresh remote
                    # has no directory there and rclone lsf exits 3: a missing
                    # destination cannot be the source folder, which exists.
                    if proc.returncode not in (0, 3):
                        raise die(
                            f"Could not check offload destination {dest}:\n{tail(proc, 'rclone')}",
                            fix=f"rclone lsd {rem}",
                        )
                    if proc.returncode == 0 and TOMBSTONE_NAME in proc.stdout.splitlines():
                        retry = f"{program()} offload P1 --remote nas:archive"
                        if staged is not None:
                            # The object already landed beside the folder itself.
                            stray = shlex.quote(remote_archive_object(dest, staged.name))
                            retry = f"rclone deletefile {stray} && {retry}"
                        raise die(
                            f"{dest} is the folder being offloaded, not a separate destination; "
                            "no local files were deleted.",
                            fix=retry,
                        )

            raced = not dry_run and is_offloaded(folder)

            if dry_run:
                pruned = (
                    would_prune(existing_meta, dests, all_remotes, retain, pfx or folder.name) if codec else 0
                )
            elif not raced:
                # Pruned once every remote holds the new object, and before the
                # local files go: a failure above raises first, so nothing old
                # is removed until the new copy exists everywhere.
                arch = meta.get("archive")
                if codec and isinstance(arch, dict):
                    pruned = prune_versions(arch, all_remotes, retain, pfx or folder.name)

            git = git_row(run, folder, dry_run=dry_run)
            if raced:
                # The other run has already deleted what it offloaded, and its
                # tombstone is the only index of what is on the remote.
                skip = "offloaded-during-offload"
                hard_exit = True
                warn(
                    f"{display(folder, base_path)}: offloaded by another process during the offload; "
                    "its tombstone and local files were left alone"
                )
            elif dry_run:
                if not as_json:
                    note(
                        remote_message(
                            "Would offload (and delete local files)", display(folder, base_path), dests, git
                        )
                    )
                    if codec:
                        caption(f"Would compress {file_count} file(s) into one {codec} object")
                    if pruned:
                        caption(f"Would remove {plural(pruned, 'older copy', 'older copies')}")
            elif not git_ok:
                # Ends exactly like a push: copied, recorded, and still live.
                # An offloaded_at here would call a live folder offloaded, and
                # the next push would die on its "leftovers".
                write_tombstone(folder, meta)
                if not as_json:
                    ok(remote_message("Pushed", display(folder, base_path), dests, git))
                warn(f"{display(folder, base_path)}: the git step failed, so its local files were kept")
            else:
                # Mark offloaded *before* deleting: if deletion is interrupted,
                # the folder reads as offloaded-with-leftovers (a verify notice,
                # and restore still works) rather than as a silently emptied live
                # folder that nothing knows is safe on the remote.
                meta["offloaded_at"] = clock.now_stamp()
                write_tombstone(folder, meta)

                changed, undeleted = delete_archived_contents(folder, manifest)
                leftover = [*changed, *undeleted]
                shown = display(folder, base_path)
                if changed:
                    warn(
                        f"{shown}: {plural(len(changed), 'file')} changed or appeared after packing "
                        f"and stayed local, unuploaded: {_listing(changed)}"
                    )
                if undeleted:
                    # Uploaded, and only the unlink failed: saying "unuploaded"
                    # here sent people looking at the wrong end of the copy.
                    warn(
                        f"{shown}: {plural(len(undeleted), 'file')} uploaded, but could not be "
                        f"deleted locally: {_listing(undeleted)}"
                    )

                if not as_json:
                    shown = display(folder, base_path)
                    ok(remote_message("Offloaded (local files deleted)", shown, dests, git))
                    if pruned:
                        caption(f"Removed {plural(pruned, 'older copy', 'older copies')}")
        git_repo_lines(run, folder, retry=retry, dry_run=dry_run, as_json=as_json)

        results.append(
            {
                "folder": display(folder, base_path),
                "prefix": pfx,
                "category": cat_name,
                "size": size,
                "file_count": file_count,
                "remotes": all_remotes,
                "archive": meta.get("archive"),
                "pruned": pruned,
                "leftover": leftover,
                "offloaded": not dry_run and git_ok and not skip,
                "git": run.folder_json(folder) if run else None,
                "dry_run": dry_run,
                **({"skipped": skip} if skip else {}),
            }
        )

    if not as_json:
        git_batch_summary(run, dry_run=dry_run)
    if as_json:
        emit_json(results)
    if hard_exit or (run is not None and run.failed()):
        raise typer.Exit(1)
