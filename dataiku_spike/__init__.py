"""Running the checker inside Dataiku DSS (spike, branch `dataiku`).

The repo is imported into a Dataiku project library from Git; a notebook or Python recipe there
calls one function from this package and never holds any logic of its own:

    from dataiku_spike.connection_test import main;  main()
    from dataiku_spike.run import main;  main(folder="dokumen_uji", subfolder="skdu_tw3")

The name is not `dataiku` on purpose: that would shadow Dataiku's own `dataiku` package.
See README.md in this folder.
"""
