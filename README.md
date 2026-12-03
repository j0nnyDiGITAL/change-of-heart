# Change of Heart 2.0

An unofficial Windows save editor for **Persona 5 Royal (PC / Steam)**. Not affiliated with Atlus or Sega. Existing in-app artwork is retained; game artwork is not covered by the code's MIT license.

[Download the Windows ZIP](https://github.com/j0nnyDiGITAL/change-of-heart/releases/tag/v2.0.0). Extract it and run **P5R_Save_Editor.exe**.

1. Close the game and keep an independent backup.
2. Load a Steam save slot or browse to a supported save. Review the changes before confirming.
3. **Save** updates that disk slot after creating a verified backup. **Save a Copy** exports a separate file. Uploads are copy-only.
4. Use **Backups & Safety** for recovery. Compare is read-only unless you separately preview and confirm a supported transfer.

Windows PC / Steam was tested. Other platforms were not verified for this release.

For source builds, install the Python dependencies in requirements.txt and run **python main.py**. Run fixture tests with **python -m unittest discover -s tests**. Optional historical-save tests require separate fixtures.
