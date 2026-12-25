# Safety

What Wick promises about your files, and the test that holds it to each promise. The tests run on every change,
and a promise without a test isn't listed here.

## Compressing

| Promise | Test |
|---|---|
| A result replaces the original only once it's checked; if any step fails, the original is back where it was | `tests/test_invariants.py::test_placing_a_result_never_loses_a_file_or_lies` |
| A lossless JPEG XL turns back into the exact original JPEG, even after the bin is emptied | `tests/test_engine.py::test_jpeg_rebuilt_when_bin_emptied` |
| Previews, Broken Files and Similar Photos decode in a separate, limited worker, so a damaged file can't crash Wick | `tests/test_sandbox.py::test_pictures_come_back_as_checked_raw_pixels`, `tests/test_sandbox.py::test_a_decoder_that_crashes_or_hangs_never_takes_wick_with_it` |
| Scanning, metadata, preview frames and quality checks read files in that worker too: the programs that read them (ffprobe, FFmpeg's analysis, the quality measures) run with its restrictions, and on Windows can't change your files | `tests/test_sandbox.py::test_untrusted_programs_run_inside_a_worker_and_their_output_comes_back`, `tests/test_sandbox.py::test_untrusted_programs_cannot_change_your_files`, `tests/test_sandbox.py::test_metadata_is_read_in_a_worker`, `tests/test_sandbox.py::test_picture_details_for_the_scan_are_read_in_a_worker` |
| Compressing and converting run their programs (FFmpeg, cjxl, gifsicle, Pandoc...) in that worker too: they write only to a hidden work folder beside the original (on Windows the one place a low-integrity process may write), Wick moves the checked result out (a rename on the same drive: nothing is written twice) and makes it an ordinary file of yours again, and the work folder goes when the file is done. Hardware encoders and LibreOffice still run in Wick | `tests/test_sandbox.py::test_while_a_file_is_worked_on_its_programs_run_in_a_worker_and_write_only_to_its_work_folder`, `tests/test_sandbox.py::test_compressing_runs_the_encoder_in_a_worker_and_leaves_no_work_folder`, `tests/test_sandbox.py::test_an_encode_in_a_worker_reports_its_progress_as_it_goes_and_can_be_stopped`, `tests/test_video_parts.py::test_a_video_s_parts_are_encoded_in_restricted_workers_too`, `tests/test_invariants.py::test_placing_a_result_never_loses_a_file_or_lies` |
| The libraries that open your files while they're compressed, converted or previewed (Pillow, pikepdf, fontTools, archives) run in that worker too; Wick checks that its answer is a real file inside the work folder before using it, a crash fails only that file, and Cancel ends it | `tests/test_isolated.py::test_pictures_are_never_opened_in_wick_while_compressing`, `tests/test_isolated.py::test_pdfs_and_fonts_are_never_opened_in_wick_while_converting`, `tests/test_isolated.py::test_an_answer_that_points_elsewhere_or_is_the_wrong_kind_is_refused`, `tests/test_isolated.py::test_a_worker_that_crashes_fails_that_file_only`, `tests/test_isolated.py::test_cancelling_ends_a_step_that_doesnt_stop_by_itself` |
| A video that fails its test play is rejected | `tests/test_video_budget.py::VerifyDecodeTests::test_new_errors_or_a_failed_decode_are_rejected_with_ffmpegs_words` |
| A file changed while it was being compressed is left alone | `tests/test_invariants.py::test_an_original_changed_while_working_is_left_alone` |
| Output names are always safe file names | `tests/test_invariants.py::test_an_output_name_is_always_a_safe_file_name` |
| Program and system folders are skipped | `tests/test_units.py::test_scan_skips_program_and_system_folders` |
| Motion and Live Photos keep their video | `tests/test_media_safety.py::test_motion_photos_and_live_photos_keep_their_parts_together` |
| A scan never goes round a link back into its own folder | `tests/test_bug_properties.py::test_a_walk_lists_each_real_folder_once_and_never_goes_through_a_link` |
| Cloud-only files (OneDrive, iCloud) are never opened, so they aren't downloaded | `tests/test_cleanup.py::test_cloud_only_files_are_never_opened`, `tests/test_speed_ux.py::test_app_libraries_and_icloud_only_files_are_left_alone` |

## Undo

| Promise | Test |
|---|---|
| Undo either finishes or changes nothing | `tests/test_invariants.py::test_undo_either_finishes_or_changes_nothing` |
| Undo brings back the file its run put in the bin, not a newer one with the same name | `tests/test_invariants.py::test_undo_finds_the_bin_item_its_run_put_there_not_the_newest` |
| One file that can't be undone doesn't stop the rest | `tests/test_bug_properties.py::test_one_files_undo_error_never_stops_the_rest` |
| History keeps every record while a job, Undo and Remove from History write it at once (model-checked: `docs/specs/JournalFile.tla`) | `tests/test_journal_contracts.py::test_a_record_written_while_history_is_being_trimmed_is_kept`, `tests/test_journal_contracts.py::test_many_workers_undo_and_trim_at_once_lose_nothing` |
| Any file name, Unicode line breaks included, keeps its History record | `tests/test_journal_contracts.py::test_a_file_name_with_a_unicode_line_break_keeps_its_record` |
| A damaged History file never stops History from opening | `tests/test_journal_contracts.py::test_reading_history_never_raises` |
| Resuming a job never skips a file it didn't finish, whenever the app stopped (model-checked: `docs/specs/PendingStart.tla`) | `tests/test_journal_contracts.py::test_a_tick_from_an_earlier_job_never_skips_a_file_of_the_next`, `tests/test_journal_contracts.py::test_remaining_is_exactly_the_files_not_done_and_still_there` |

## Clean Up

| Promise | Test |
|---|---|
| Duplicates count as the same only when every byte is | `tests/test_bug_properties.py::test_files_count_as_the_same_only_when_every_byte_is` |
| A duplicate edited without changing its size is never replaced by a hard link | `tests/test_bug_properties.py::test_a_duplicate_edited_to_the_same_size_is_never_linked`, `tests/test_invariants.py::test_a_hard_link_needs_the_same_contents_not_just_the_same_size` |
| Nothing is deleted permanently where Windows would skip the Recycle Bin | `tests/test_cleanup.py::test_trash_refuses_what_windows_would_delete_permanently` |
| Duplicates moved to the bin can be undone | `tests/test_cleanup.py::test_duplicates_trash_and_undo` |
| Uninstalling a Mac app never takes another installed app's files | `tests/test_invariants.py::test_uninstalling_a_mac_app_never_takes_another_installed_apps_files` |
| The administrator step on Windows is fixed code; your choices are only data it reads, and it checks every path again | `tests/test_powershell.py::test_windows_cleanup_runs_a_fixed_script_with_the_choices_as_data`, `tests/test_powershell.py::test_elevated_command_carries_the_script_and_reads_data_from_its_file`, `tests/test_cleanup_extras.py::test_the_removal_script_rechecks_every_path` |

## AI apps (MCP)

| Promise | Test |
|---|---|
| Program and app data folders are refused even when allowed by mistake | `tests/test_mcp.py::test_appdata_is_refused_for_real` |
| Undo refuses files changed after they were compressed | `tests/test_mcp.py::test_undo_refuses_files_changed_after_compressing` |
| Downloads only use HTTPS | `tests/test_bug_properties.py::test_downloads_take_only_https_addresses` |

## Found and fixed

Problems that could have lost or replaced the wrong file, each now covered by a test above:

- **0.3.0:** hard links compared only sizes; undo could bring back the wrong file of the same name; a file
  changed while it was compressed was replaced by the old version's result; a failed save could leave the
  original in the bin without a History entry; the Windows administrator step ran a script another program could
  change. See [the release notes](releases/v0.3.0.md).

Found something? Open an issue, or for a security problem, follow [SECURITY.md](../SECURITY.md).
