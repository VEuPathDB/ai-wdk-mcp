---
type: Decision
title: An enrichment on a held step is read again by its values
description: EnrichmentService reads a complete analysis on a step the caller holds when its analysis type and stable parameter values equal the ones the call would send, instead of adding another, and states the genes analyzed as the step's genes of the named organism. Adding an analysis on every call, a match by display name and the step's count under a named organism were rejected.
tags: [wdk, enrichment]
status: stable
---

# The choice

`run_batch(step_id=...)` runs on a step the caller holds, such as a researcher's strategy
step. It lists the step's analyses once (`GET /users/{id}/steps/{id}/analyses`, WDK
`StepAnalysisInstanceService.getStepAnalysisInstanceList`, which answers each analysis's
`analysisId` and `displayName`) and reads each one (`GET .../analyses/{id}`,
`getStepAnalysisInstance`, through `veupathdb-py` `StrategyAPI.get_step_analysis`), which
answers its `analysisName`, its stable parameter values under `parameters` and its calculated
`status`. An analysis is read again when its status is `COMPLETE`, its `analysisName` is the
plugin the call runs (`go-enrichment`, `pathway-enrichment`, `word-enrichment`) and its
`parameters` equal the values the call would send: the form's defaults with the GO ontology
and the organism set. Any other analysis is left alone and a new one is added. The reads run
at most three at a time. An analysis whose read fails (a 404 for a tab deleted on the site, a
5xx under load, an instance WDK no longer validates against the step) is not reusable, and the
enrichment goes on without it. An analysis
the researcher ran on the site with the same values is read like one the service added. A
temporary step (`run_batch` by search and parameters) is new, so it lists nothing.

With a named background organism, `total_genes_analyzed` is the number of the step's genes of
that organism: one standard report of `gene_source_id` and `organism` over every record,
counted once per gene. The site's plugins analyze exactly those genes: ApiCommonWebsite
`EnrichmentPluginUtil.getOrgSpecificIdSql` joins the step's ids to `GeneAttributes` where
`organism` is the form's value, so the genes are counted under the organism term the analysis
sends, not the name the caller wrote. The report shows the organism in italic tags, which are
stripped before the comparison. With no background named, the step's count stands, since the
form then offers one organism.

# What was rejected

**A new analysis on every call.** Each call added up to five tabs to the step's page on the
site, one per analysis type, and the same question asked twice showed ten.

**A match by display name.** A name the service writes states its own values only while no
one edits the analysis: a researcher who changes the parameters of a named analysis on the
site and runs it again keeps the name, and the service would read a result of other values.
WDK's own default names (`GO Enrichment`) state no values at all.

**The step's count under a named organism.** On a result of several organisms the step's
count states every gene, while the analysis tested one organism's genes, so every per-term
fraction read against it was wrong.

# What would prove this wrong

`tests/unit/wdk/enrichment/test_an_analysis_on_the_step_is_read_again.py` and
`tests/unit/wdk/enrichment/test_a_named_organism_counts_its_own_genes.py`.
`tests/unit/separation/test_request_charges.py` replays the recorded plasmodb run and
requires the by-value path to cost the requests it recorded.
