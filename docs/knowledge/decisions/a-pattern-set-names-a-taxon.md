---
type: Decision
title: A pattern set names a taxon
description: A phyletic pattern's set takes the name of a clade, a genus, a species or a genome, and code reads it from OrthoMCL's own taxonomy to every genome under it, never capped; a set leaves out the genomes its excluding entries name. A lookup the caller copies codes from, and a taxon set kind of its own, were rejected.
tags: [orthomcl, phyletic, taxonomy]
status: stable
---

# The choice

An entry of `codes` (and of the new `excluding`) on `codes`, `each_species_of` and
`each_genome_of`, and an entry of `all_except`, is a code or a name. A code the taxonomy
holds is read as before. Any other entry is a name, read as every taxon it names: the
clades whose label it is, the genome whose label it is, the genomes whose species is it and
the genomes whose genus is it. A species name so covers a genome labelled with the bare
species name and every strain beside it, and a genome's full label names that genome. The species is `veupathdb.domain.parameters.species_of` of the
genome's label, the rule `each_species_of` groups by, and the genus is its first word. An
entry that names nothing is refused with every such entry listed. `excluding` takes the same
entries and subtracts their genomes; a set left with no genome is refused.

The taxonomy is the helper record OrthoMCL serves (`ortho_taxonomy`, the `RootTaxons` and
`Taxons` tables). On qa.orthomcl.org on 2026-12-05 it holds 888 genomes under 47 clades and
no clade below the order: Haemosporida holds 65 genomes, Plasmodium 63 of them, and
Plasmodium falciparum 20. A genus or a species is therefore never a clade, and is read from
the genome labels.

# Why

A caller that needs every strain of a species copied codes from `lookup_phyletic_codes`,
which ranks and caps every match past the labels that hold each query word, and lost strains
(CD01 and IT of P. falciparum, YM of P. yoelii) without a sign. A name read by code from the
whole taxonomy is complete.

# What was rejected

**Codes copied from the lookup.** A query that names one strain holds only that strain's
label, and the lookup caps the rest; a list of strains is only right whole.

**A set kind of its own for a taxon.** Every set kind already reads a list of entries, so a
name is one more entry form; a separate kind would need its own exclusion and its own
species and genome forms.
