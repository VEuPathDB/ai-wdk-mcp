---
type: Decision
title: An enrichment on a held step is named and read again
description: EnrichmentService names every analysis it adds by its type, ontology and organism, reads a complete analysis of that name on a step the caller holds instead of adding another, and states the genes analyzed as the step's genes of the named organism. Adding an analysis on every call, a by-name match on WDK's own default names and the step's count under a named organism were rejected.
tags: [wdk, enrichment]
status: stable
---

# The choice

`run_batch(step_id=...)` runs on a step the caller holds, such as a researcher's strategy
step. It lists the step's analyses once (`GET /users/{id}/steps/{id}/analyses`, WDK
`StepAnalysisInstanceService.getStepAnalysisInstanceList`, which answers each analysis's
`analysisId` and `displayName`). Each analysis the service adds carries the name
`service.instance_name` gives: the analysis type and GO ontology in words, then the organism
in parentheses (`GO enrichment, biological process (Plasmodium falciparum 3D7)`). Every other
parameter is the form's default, so the name states every value the service sets. When the
step holds a `COMPLETE` analysis of that name, its result is read; any other status, or no such
name, adds a new analysis under the name. A temporary step (`run_batch` by search and
parameters) is new, so it lists nothing.

With a named background organism, `total_genes_analyzed` is the number of the step's genes of
that organism: one standard report of `gene_source_id` and `organism` over every record,
counted once per gene. The site's plugins analyze exactly those genes: ApiCommonWebsite
`EnrichmentPluginUtil.getOrgSpecificIdSql` joins the step's ids to `GeneAttributes` where
`organism` is the form's value. The report shows the organism in italic tags, which are
stripped before the comparison. With no background named, the step's count stands, since the
form then offers one organism.

# What was rejected

**A new analysis on every call.** Each call added up to five tabs to the step's page on the
site, one per analysis type, and the same question asked twice showed ten.

**Matching WDK's default names.** An analysis the researcher ran on the site carries the
form's own display name (`GO Enrichment`) and parameters the service cannot read from the
list, so the service reads only an analysis it named. A researcher who changes the
parameters of such an analysis on the site and runs it again keeps its name; reading its
parameters needs the instance read (`GET .../analyses/{id}`), which `veupathdb-py` does not
offer yet.

**The step's count under a named organism.** On a result of several organisms the step's
count states every gene, while the analysis tested one organism's genes, so every per-term
fraction read against it was wrong.

# What would prove this wrong

`tests/unit/wdk/enrichment/test_an_analysis_on_the_step_is_read_again.py` and
`tests/unit/wdk/enrichment/test_a_named_organism_counts_its_own_genes.py`.
`tests/unit/separation/test_request_charges.py` replays the recorded plasmodb run and
requires the by-value path to cost the requests it recorded.
