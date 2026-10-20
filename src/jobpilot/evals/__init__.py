"""A ruler for the triager.

Nothing in here is imported by the product: the package reads the database, never writes it, and
every file it produces lives under ``Settings.eval_dir`` -- real mail, so never the repository.

The four commands form one chain: ``sample`` picks which messages to look at, ``label`` records
what they really are, ``run`` replays the production classifier over them with a chosen backend,
and ``score`` says how well that went. Each step writes a file the next one reads, so any of them
can be redone alone.
"""
