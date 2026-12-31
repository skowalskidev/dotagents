# KPIs: what this config optimizes

Eleven KPIs govern this config and every product or PR its agents build. The first three retain their
priority order; observability and reuse strengthen them. Every change is judged against all of them, and none is ever
dropped, renamed or traded away silently: the second reader of a landing reads every removed line.

1. **Ask coverage.** Every clause Simon asked for is checked against the result and built, without
   him asking twice or running a journey check himself.

   Simon's words:
   - "one more KPI. Is that the config always, always checks what was asked and verifies its results against what was asked, such that it looks, until it has achieved what was asked. So add that to the KPIs too. And the skill is to ensure the correct user system journey, which is what was the old solution, but somehow, I've noticed that during runs, I would ask for something, and then later the result would still be missing it, and I would have to run the skill to remind Claude to do it, but this should happen automatically." (27 Nov)
   - "add this as a kpi to always make sure what i've asked for is accomplished and don't stop till it is and keep looping till it is" (15 Dec)

   Added 23 Dec 2026:
   - DO compare the result with every part of the ask, by itself. Something missing: build it, compare again, and keep looping until nothing is missing.
   - DON'T stop with a part missing, and don't wait for him to run the skill.
   - EXAMPLE: he asks for five things and four are there. The fifth is built before he hears "done".
   - TEST: asks closed without their own verdict = 0; requests where he says something was missed at most 2 in 100.

   Whether a built part works after it is deployed is counted in KPI 4, "works in practice after deployment".

   Full rules: `references/planning-and-tracking.md` §§ Asked-for work ends built, The intent ledger, Every named part on every named target; `rules/process.md` § "Run to completion"; `/sk:ship-report-and-ensure-correct-user-system-journey` §§ Phase 2, Phase 3, Phase 5, Phase 6; `rules/process.md` § Prove every point of the ask was built, before handing back; `references/planning-and-tracking.md` § Re-check the plan against the original source material, twice.

2. **Quality of results.** The delivered work is right the first time: verified, no regression, no
   rework he has to request.

   Simon's words:
   - "make sure that quality of output doesn't suffer." (27 Nov)
   - "so that these KPIs are explicit and the self-improvement. is headed in the direction of these explicit KPIs, which is quality of results and speed of results delivered." (27 Nov)
   - "when you do these refactors and rewrites, If any are needed, then ensure that there are no regressions in terms of like the features. And the quality of the outcomes and the speed of the outcomes and the results and the quality and quantity of the results that were there, so that we don't regress anything." (15 Dec)
   - "And that it performs to its best ability and potential." (16 Dec)

   Added 23 Dec 2026:
   - DO check features, quality, quantity and speed of the results against how they were before the change.
   - DON'T let a change remove a feature, or make results worse, fewer or slower.
   - EXAMPLE: a flight search that answers faster but finds fewer flights is a regression.
   - TEST: asks reopened because the result did not hold = 0; requests followed by a correction from him at most 5 in 100.

   Full rules: `references/testing-strategy.md` §§ Regression check, Defects first; `rules/engineering-standards.md` § Acceptance criteria and live verification.

3. **Speed of delivery.** The same result reaches him in fewer model turns, tool calls and repeated
   checks, with no wait the work did not need.

   Simon's words:
   - "speed up as fast and as much as you can using multiple tactics ie maybe a dynamic sustem which employs the required skills and parts of the system depending on what the task at hand needs" (27 Nov)
   - "Also, not running things like tests and checks, et cetera, after each and every single change, but moving those to be done one time at the end, fixed, and then run again to verify that they were all fixed and finished." (27 Nov)
   - "If a task is a simple change, like changing the color of a text, then that can be done, committed, and It does not need to go through a whole ordeal. Checks, et cetera. So, But when the task is more difficult, then maybe, like for a project done from, start to finish, maybe the whole gamut of the conflict needs to be run, but for simple parts or for, if the project has been finished, but then I ask for a change, then the change should, you know, be done quickly and not take a long time." (27 Nov)
   - "And If I have like follow-up requests, then these follow-up requests should also be done quickly." (27 Nov)
   - "if you run timers, I think that may not be the best way because usually the CPU is under 100% load. So these times are influenced by the CPU load, which varies drastically." (27 Nov)
   - "eg i think you can parallelise using other machines" (23 Dec)
   - "and if so then fix the config to do automatically anytime it can for any task" (23 Dec)
   - "also ensure config is fixed so that highest priority tasks are done first according to kpis ie highest ltv to cac / revenue per user ones and no redundant day long tasks are causing things to be pushed back till the cows come home i think this can be added to the kpis but kpis already have some of that so it wasn't being followed" (25 Dec)
   - "i told you to prio [private name] and it shouldn't take that long you're not following kpis" (25 Dec)

   Added 25 Dec 2026:
   - DO let the first item go before everything else on every machine: lower heavy steps and config checks wait while it uses one.
   - DO work out a promised time from measured steps, side by side where they can be. A time past twice the sum names the step that holds it.
   - DO make a proof a condition only when a named risk of this change needs it. Money, access, the pay path and small screens keep theirs.
   - EXAMPLE: tests take 8 minutes and a deploy 3 to 7, so "ready around 13:00" at 04:00 was wrong.
   - DO run tests on GitHub when it can run them. Ours are for a diagnosis, a walk, a simulator or a database.
   - DON'T run a check again on content that passed it, in any chat or folder.
   - DO cut a step over 60 minutes into parts.
   - TEST: minutes the first item waited for a machine = 0; promised times over twice their sum without a named step = 0.
   - TEST: checks repeated on content that passed = 0.

   Added 23 Dec 2026:
   - DO fit the effort to the task: a small change or follow-up is made, checked once and committed. The full process is for hard work and whole projects.
   - DO run tests once at the end, fix everything, then run them again to confirm.
   - DO work in parallel, on other machines too, whenever the parts don't depend on each other.
   - DON'T judge speed by the clock alone, because a busy computer distorts it.
   - EXAMPLE: a new text colour is one edit, one check, one commit.
   - TEST: a request takes 5 model turns or fewer in the middle case; the same check run twice on the same input = 0.

   Full rules: `references/testing-strategy.md` §§ Size the checks to the change, Quick path, Verify once, Double tap, A merge order waives evidence-only rows, Defects first; `references/parallelization.md` §§ Place tasks across machines, Parallelize across tasks AND stages; `references/session-performance.md` § End-of-session learning.

4. **Observability and monitoring.** Read real signals against acceptance criteria on a declared schedule;
   detect failures and missing or late checks, then repair and observe again.

   Simon's words:
   - "So one thing that the convict should be updated with is always having insight into what's actually going on, monitoring and observing the actual behavior. For instance, In the case of the load balancer, 1st of all, it wasn't dynamic enough, so the checks didn't happen. Secondly, there was no check skills, so it didn't even have insight into the actual, Resource numbers like CPU. Memory, et cetera. It didn't even know, like each of the machines stuff at any given point. So, It didn't know that it was under or over utilizing any single one. And it didn't do so frequently enough. So, machines were stranded idle or overloaded." (16 Dec)
   - "another KPI that you should add is one, observability and monitoring. And frequency of Checking in, to see if everything is working as intended. Such that things are working as they were initially like as their acceptance criteria in the beginning required them to work. And another example of this is the smoke deploy and post-deploy checks. and ensuring that things work. And production." (16 Dec)
   - "then after you actually observed the result and the real world. Performance of the result, then that's where you can verify and validate that something is indeed. All that it was planned to be in the initial plan, acceptance criteria. And that it performs to its best ability and potential." (16 Dec)
   - "Also, in the KPIs, it should be, um, added that you inspect the final result after it's been published, whatever that means, like push to prod, undeployed, et cetera, so that you double check and verify, and then do any follow-up fixes or turn it off, et cetera. And even with the config, um, You should also, um, you know, do the same so that, like, if you, for instance, introduce or experiment with different topologies and they turn out to be worse performing in terms of the KPIs, then, you know, you revert them, you remove them, et cetera, et cetera." (24 Dec)
   - "also ensure you deploy all what was asked and message for the things i've asked you to message for /sk:ship-report-and-ensure-correct-user-system-journey and fix the config if it still missed or drop some things to do that" (24 Dec)
   - "also audit the config that everything that was asked of it is in it and addressed and works especially the last 3 days aks ie look through chat history /sk:ship-report-and-ensure-correct-user-system-journey  but most importantly ensure it all works ie all the asks in practice after deployment and make that  a kpi or update the relvant kpi to do that /sk:meta-dotagents-copilot-start-here-for-any-task" (24 Dec)
   - "oh and loop till the config behaves accoring to kpis and like i told you and that should also be a kpi in itself which it already is so make suere the config follows all kpis including the smoke test then loop till the akss and requiremtnes and acceptacnce criteria is working perfectly post deployemnts in practice for both config and coding tasks /sk:meta-dotagents-copilot-start-here-for-any-task" (24 Dec)

   Added 23 Dec 2026:
   - DO watch production after every deploy, and every machine: processor, memory, idle or overloaded.
   - DO give everything we build logs and tests.
   - DON'T call it working because tests passed or it was merged. It works once the real result shows it. No reading is not a good reading.
   - EXAMPLE: the load balancer couldn't see processor load, so machines sat idle or overloaded and nobody knew.
   - TEST: 100% of finished changes have their real-use checks read by the deadline.

   Added 24 Dec 2026:
   - DO inspect the final result after it is published, in production or in the config. Then fix it, turn it off or revert it.
   - DO turn a harmful change off first. Then check whether the failure was real or a fault in our logging, before naming a cause.
   - DON'T keep a config change that makes the KPIs worse. Revert it and remove it.
   - EXAMPLE: the first two iPhones reported a paywall video error and it was turned off. The check afterwards showed the phones' own error, not a logging fault.
   - TEST: published changes without an inspected result by their deadline = 0.
   - DO count an ask as finished only when a real event after it went live shows the behaviour he asked for, read by someone who didn't build it.
   - DON'T count a landing, a green test, a registration or "the program ran" as that event.
   - EXAMPLE: the queue change 860af196 ("no launch line names finished work") was marked observed on 23 Dec at 01:23 because its script had been called. On 24 Dec at 09:47 the queue put a second worker on a change that was already reviewed.
   - TEST: asks live for more than 24 hours with no real event and no named event they wait for = 0; asks whose newest event fails = 0; share that works = 100%.

   Full rules: `references/planning-and-tracking.md` § Runtime asks; `references/git-pr-deploy.md` § Prod check after every production deploy; `references/contracts-and-outcomes.md` § Evidence from plan through real use; `references/machine-monitoring.md`; `references/machine-monitoring.md` § Cadence and findings; `rules/engineering-standards.md` § Acceptance criteria and live verification; `rules/process.md` § "Run to completion"; `references/git-pr-deploy.md` § Shipping is not done; `references/contracts-and-outcomes.md` § Works in real use.

5. **Build on giants.** Custom-over-upstream review findings measure this goal; existing-tool advice is linked below.

   Simon's words:
   - "I think it always makes sense to build on the shoulders of giants instead of reinventing the wheel" (12 Dec)
   - "another KPI should be to stand on the shoulders of giants. So if there are already best most popular packages, libraries, or anything like that, then we should build on top of those rather than reinventing the wheel, to take advantage of maintained and tested packages, but these cannot be niche. They have to be the best practice, most popular ones, of course." (16 Dec)
   - "so using existing packages etc almost always wins and if a package cannot do a few things which we don't even care about then we still default." (16 Dec)
   - "And even if the existing solutions don't do exactly as we want them to do. Then, We should still default to using them. And research because maybe the research was wrong and they do, there's a high chance that they still do. Um, what you think they don't do." (16 Dec)
   - "yes remove any of our own handling and oursource as much to the model as possible we should be ralying on it as much as possible" (17 Dec)
   - "instead of blindly fixing the config to od the research and see if we can stand on the shoulders of giants ie existing packages and repos to fix issues permanently instead of always patching" (18 Dec)
   - "don't only pick one part, try to see if it can just completely replace the parts of the comfig which are eligible for it to replace" (18 Dec)

   Full rules: `references/code-best-practices.md` §§ Mainstream first; `rules/engineering-standards.md` § Choose mainstream, widely-adopted tools.

6. **Accuracy.** (new, 23 Dec 2026)

   Simon's words:
   - "The. One that is missing is accuracy of what was built, such that based on what was asked, And all of the artifacts and input and materials, mockups, et cetera, anything that was provided, that the end result is accurate. With what was asked in the acceptance criteria? Now, I know it may go beyond that, which is fine. But at least it's still accurate with the acceptance criteria as well. So I think that's the one we should also add." (23 Dec)

   Added 23 Dec 2026:
   - DO match every acceptance criterion and everything he supplied, compared with the originals and not with a summary.
   - DON'T change a point he gave without his OK. Going further is fine while every criterion still holds.
   - EXAMPLE: the mockup shows the button at the bottom. A working button in the middle is built, but not accurate.
   - TEST: each point is marked match, different or missing by someone who didn't build it; 100% match.

   Full rules: `references/workflow-loops.md` § Build from a supplied design source; `references/testing-strategy.md` § Production source fidelity; `/sk:ship-report-and-ensure-correct-user-system-journey` §§ Phase 2, Phase 3, Phase 5, Phase 6; `references/planning-and-tracking.md` § Re-check the plan against the original source material, twice; `rules/process.md` § Prove every point of the ask was built, before handing back.

7. **Business result.** (new, 23 Dec 2026)

   Simon's words:
   - "And maybe this one should be added. However, we don't know, we cannot measure the LTV tech before something has been built, but maybe in the decision making, where it is possible to look at the LTV tech and revenue per user. For instance, turning off AB test arms that, in the decision making, that, The decision making always comes with the LTV tac. And revenue per user. That the decision making always happens based on that and recommends answers based on that. And that, um, the agent, Their decision making is based on that." (23 Dec)
   - "highest priority tasks are done first according to kpis ie highest ltv to cac / revenue per user ones" (25 Dec)

   Added 25 Dec 2026:
   - DO work in the one order of `/sk:plan-set-priorities`, which he confirms each morning: what he placed; what has a date (production broken or money wrong: now) or holds up money; the largest expected gain in LTV:CAC and revenue per user for the work left; the rest.
   - DON'T let an item without a number go first by itself. It ranks last and is called that.
   - DO give every open item its number, buyers or revenue a week: measured, or a guess with its source, or "no sales effect". Never an invented lift.
   - TEST: the first three items' share of machine time goes up; it stands in the line he sees each day.

   Added 23 Dec 2026:
   - DO give LTV:CAC and revenue per user with every business decision, and recommend what they say.
   - DON'T invent a number for something that isn't built. Name the number it's meant to move and the date we read it.
   - EXAMPLE: turning off an A/B test arm.
   - TEST: 100% of business decisions carry both numbers, or say why they can't be measured yet.

   Full rules: `/sk:plan-corroborated-data-verdict-ltv-cac-revenue-per-user`; `references/research.md` § Independent judges; `rules/process.md` § Claims about third parties; `/sk:plan-corroborated-data-verdict-ltv-cac-revenue-per-user` §§ Corroborated data verdict, 1 · Frame; `references/parallelization.md` § Place tasks across machines.

8. **Don't water down the config.** (new, 23 Dec 2026)

   Simon's words:
   - "don't water down the config but it should be allowed to be changed when necessairy, otherwise add new text to the existing text and reword only if the change ie rewording is needed but default to building on top of it to prevent regresssions. also i like the kpis as specific examples and the general advice not watered down statements." (23 Dec)
   - "so once again keep original verbatim and add to it" (23 Dec)
   - "this should be a kpi in itslef" (23 Dec)
   - "to always include, like the original words, which I have spoken, such that the Config contains them" (24 Dec)
   - "I want you to have it such that the config when it's self-improves, it includes the raw references." (24 Dec)
   - "if any raw references are sensitive, then of course the security check should flag those and we should not expose any project sensitive data, which we're working on. Even if I say it myself. So those parts need to be made generic instead." (24 Dec)

   Added 23 Dec 2026:
   - DO keep the existing text word for word and add the new text to it. That is the default for every rule, skill, KPI and example.
   - DO change or remove text when it's needed: it is wrong, it contradicts something newer from Simon, or it repeats another line. Say which of these it is, and show the old and new line.
   - DON'T shorten, soften or summarise Simon's words. A summary may stand beside them, never in their place.
   - EXAMPLE: "keep looping till it is" had become "is checked against the result". The loop was gone, and nobody noticed.
   - TEST: config changes that remove or reword a line without a named reason = 0, read by the reader of the landing. A guard or a rule text leaves with one line of reason and no more (30 Dec 2026, § Guards).
   - DO keep Simon's raw words beside every rule that came from him, in the whole config and in every self-improvement.
   - DON'T publish a sensitive part, even when he said it himself. Make that part generic and keep the rest word for word.
   - EXAMPLE: these KPIs. Each one holds his own words first, then the DO, DON'T, EXAMPLE and TEST lines.
   - TEST: rules that came from him without his words beside them = 0; sensitive details in a quote = 0.

   Full rules: `/sk:agent-config-update`; `references/config-writing-standard.md` § Keep the existing words; `references/config-writing-standard.md` § Simon's raw words stand beside the rule.

9. **Written in the config's language.** (new, 23 Dec 2026)

   Simon's words:
   - "Maybe we should make sure that the structure of the KPI reuses the language that's programmed in the Config" (23 Dec)
   - "to keep it dry and to not repeat it there, maybe it should reference that, such that it is, um, Used for everything in the config, et cetera, including the KPIs." (23 Dec)
   - "so that both the KPI is pointing in referencing them and also the original parts of the conflict are also reusing them so that we have no net loss of information. And no introduction of copying stuff, which is not as complete as it's original." (23 Dec)

   Added 23 Dec 2026:
   - DO write every part of the config, these KPIs included, the way `references/config-writing-standard.md` says. That file owns the language.
   - DO write specific examples and the general advice together.
   - DO keep the full rule in one place, and point to it from every other place that needs it.
   - DON'T copy a rule into a second place, or leave a shorter copy that passes for the whole rule.
   - EXAMPLE: "work in parallel" is one line in KPI 3. How to do it sits in `references/parallelization.md`, and the KPI and the rules both point there.
   - TEST: rules written out in full in two places = 0; pointers to a section that doesn't exist = 0; information lost in a move = 0.

   Full rules: `references/config-writing-standard.md`; `references/config-writing-standard.md` §§ The always-loaded rules, The shape, The three things, Reference a config part, Keep the existing words.

10. **All KPIs together.** (new, 24 Dec 2026)

   Simon's words:
   - "Well, I am wary of, um, things. Only, um, looking into their individual KPIs because then they will over optimize instead of seeing the whole big picture. So maybe that is not a good approach because traditionally when individuals optimize towards their own KPIs, then the overall organization struggles. Because the whole organization is not aligned. So I think the KPIs should be held together and always looked at as a whole. And I think that in itself should be added as a KPI, such that the overall direction, i.e. the whole list of KPIs is always considered and optimized towards instead of any individual one." (24 Dec)
   - "and i think that you still don't adhere to the kpis in the new config config so maybe audit that too to ensure all is primed for adherence and opitimisation towards kpis as a whole and that in itself should be a kpi or addign ot an existing one /sk:meta-dotagents-copilot-start-here-for-any-task" (24 Dec)

   Added 24 Dec 2026:
   - DO judge every change, agent and trial on the whole list, end to end: from his ask to the checked result.
   - DON'T give an agent a KPI of its own to push. Every agent answers for the whole list.
   - EXAMPLE: a cleaner that frees more disk but deletes files the next build needs made the whole slower. It failed.
   - TEST: changes kept that improved one KPI and made another worse = 0. Every trial report shows all KPIs side by side.
   - DO measure how the agents themselves behave against all ten every day, the Orchestrator first, and repair the worst number the same day.
   - DON'T report one KPI alone, and don't call a KPI met without a reading.
   - EXAMPLE: on 24 December 120 of 325 Orchestrator replies were over 120 words while the 120 word rule stood in every session.
   - TEST: ten numbers per long chat per day, unread = 0; a number that misses its target two days in a row without a landed repair = 0.

   Full rules: `KPIS.md` § Units; `references/planning-and-tracking.md` § Runtime asks; `references/session-performance.md` § Adherence to the ten.

11. **No waste.** (new, 27 Dec 2026)

   Simon's words:
   - "the KPI is also, should say, to reduce any wasted token spend so that all tokens are used as efficiently as possible. And that Tokens are not burned on tests which are redundant and do not make material and meaningful contributions. These tests should be eliminated and not run" (27 Dec)
   - "Remove, and check for any waste, such as running the same checks, when they only need to be run once, or doing things out of order. where now they need to be checked twice or more, making things wait for other things when they shouldn't be" (27 Dec)
   - "tokens should be spent on... um, building efficiently, correctly the first time, without follow-up fixes, as a result of broken or buggy code. And... we want to... reduce to zero any wasteful token spend." (27 Dec)
   - "this should be the default behavior anyway" and "The config, you know, should work for itself and for coding tasks the same way" (27 Dec)

   - "make sure you don't ... run wastefully and redundant stuff on the actual work as in the PRs ... forever work, which never finishes ... when I want to merge something, I will tell you" (31 Dec)
   - "we run lean and efficiently in terms of token usage. And I think the token usage can be the number one primary heuristic because everything will follow on from there" (31 Dec)

   FIRST MEASURE: tokens per FINISHED piece (a merged PR, a landed fix, a closed ask), read beside quality and never as raw tokens, or doing nothing would win. Read by hand from the transcripts, weighted by the price list; no program reads it per piece yet.

   Added 27 Dec 2026:
   - DO put the parts in order before the first edit, for config and code alike: what each part needs, what holds everything up, what runs side by side.
   - DO run a test only when it can fail because of this change and nothing else already proves the same. Remove one that proves nothing.
   - DON'T run a check twice on the same content, start one that a later step makes void, or wait for something the next part does not need.
   - EXAMPLE: four small fixes in the same files get four commits, one test run and one reader.
   - TEST: tool calls that repeat a check on unchanged files or ask a running job again, at most 1 in 100.
   - TEST: tests removed as redundant without naming the test that still covers the case = 0.

   Simon's words, 31 Dec 2026:
   - "maybe our Config needs a cleanup of the redundant junk that's just wasting resources in terms of compute cost and tokens."
   - "these automatic garbage scripts. They probably were created by automatic optimizations to optimize the KPI as a whole, but ended up backfiring and actually regressing us. So fix it so that it doesn't happen in the future and maybe even put it in the KPI."

   Added 31 Dec 2026, the config's own cost:
   - DO count what a repair costs while it runs, not only what it repairs. A repair first changes or removes what is there. Something new that runs by itself says in its commit what it costs per hour (processor seconds, text put into chats) and what goes for it, and the reader of the landing looks at that first.
   - DO let what runs by itself run once for all chats, and only when something changed.
   - DO weigh cost against use: a part is a candidate to go when it ran often, cost a lot and changed nothing, or when another part does the same.
   - DON'T take a part out because time passed. One that didn't run costs next to nothing, and its case may be rare (a restart, a new machine, a lost login, a quota end, a restore) or he was away. Count the chances it really had. Unknown stays.
   - DO have somebody read what a part is for before it goes. The nightly run only names candidates with their numbers. The commit says what still catches the fault, and git brings the part back. What protects money, access, secrets, messages, deleting and others' work stays, and gets cheaper.
   - EXAMPLE: in December the scripts and hooks grew from 52,000 to 244,000 lines with their tests. Of 149 new scripts 69 name his words in their commit, 80 don't, and 35 mention the nightly or after-session learning. Of 2,032 KPI lines in the commits about 1,600 claimed a gain, 14 a loss and 16 named the processor. On 31 December they used about half of the Mac he works at and the chats a twentieth.
   - EXAMPLE: he is on holiday for 30 days and only small things run. Nothing is taken out for that. "So that cannibalize itself as a result." (his words, 31 Dec)
   - TEST: our own programs' share of each machine's processor, day average, under 10 in 100; text our hooks add per message, going down.
   - TEST: a landing after which that share rose, not looked at the same day = 0.

   Full rules: `references/parallelization.md` § Order the work; `references/testing-strategy.md` § Verify once; `references/session-performance.md` § Adherence to the ten.

Four KPIs were added on 23 Dec 2026: 6, 7, 8 and 9, KPI 10 on 24 Dec 2026 and KPI 11 on 27 Dec 2026. Every change is judged against them too, so against all eleven. Where a page still says "the ten", it means this whole list.

Simon's words, for all of them:
- "ensure in the future That these KPIs aren't lost, so the Config always knows what it's optimizing towards, which is quality of results and speed of delivering those results." (27 Nov)
- "So ensure that maybe there is some very clear explicit file with the KPIs and these KPIs are not removed. And any change always checks against those KPIs and is judged whether it meets the KPIs" (27 Nov)
- "the conflict should self-improve towards these KPIs after runs in the self-improvement. And it should get better and better at all the KPIs." (27 Nov)
- "Anything that the convict builds should also Satisfy the KPIs, such that anything it builds also has logs and tests, et cetera." (16 Dec)

- DO judge every config change against all eleven, and hold every PR and product the config builds to the same list.

DEFAULT: improve speed only while ask coverage and quality hold. A change that buys speed by lowering
either is a TRADE-OFF: it lands only with Simon's yes. A change that improves none is not a repair.


DO write acceptance criteria before implementation for every changed behaviour, including frontends and pure logic.
Map each criterion to a test, a failure-isolated background signal, its real-use check, owner, cadence and deadline.
Before merge, require current-head test proof and an armed observation; after deploy, require smoke and observed
criterion results. A fixture or a registration is not real-use proof. Missing signals remain unknown or overdue,
never healthy. `references/contracts-and-outcomes.md` owns the shared evidence contract.
Server placement follows this priority order when comparing throughput and idle capacity. [Placement policy](references/parallelization.md#place-tasks-across-machines)

## Format

Each KPI is a set of indicators with a target, as Google SRE writes them: an SLI, "a carefully
defined quantitative measure", and an SLO, "a target value ... measured by an SLI", of the form
`SLI ≤ target` ([Google SRE book, Service Level Objectives](https://sre.google/sre-book/service-level-objectives/)).
Window: every session Simon typed in that started in the last 14 days, compared with the 14 before
(`bin/kpi.py trend`); delegated workers and automated pipelines are excluded. A row whose SLO is
`= 0` is an invariant a gate enforces, not a rate with an error budget.

Session wall-clock time swings with machine load (other sessions' builds and simulators share the CPU) and is
mostly model latency, so it is reported and never decides the session effort score. Counts decide: turns, tool calls, output
tokens, repeated checks. Shared machines make timings noisy ([CodSpeed: noisy neighbours in CI](https://codspeed.io/blog/benchmarks-in-ci-without-noise)),
which is why benchmarking tools prefer counted work to timers.

Migration admission uses per-task elapsed completion including handover against its recorded stay
estimate. That unit's measured stop protects completion time; it does not rank whole sessions.

| KPI | SLI | SLO | Enforced by |
|---|---|---|---|
| Observability | Landed changes with all required distinct real-use observation windows read by their deadline / landed changes whose check is due | = 100% | `kpi.py units` joins independent native config landing history and covered product merge inventory to source-offset observation results; missing registrations and uncovered intervals remain explicit |
| Observability | Scheduled slots read by the target plus 60-second probe grace / expected slots per active system part | = 100% | same → scheduled samples and maximum gaps; five-minute targets cover balancer, queue, hooks, workers and deploys, with successful empty reads counted, unavailable sources explicit, and unconfirmed owner ends capped by the sampler lease |
| Observability | Known real failure to first detection, per part | ≤ check target + 60 s | same → timestamped first-bad and detected events; unknown onset is reported separately |
| Build on giants | Custom-over-upstream review findings (hand-rolled logic a model feature, SDK or library covers) per PR, last 7 days | ≤ 0.1 | `/sk:ship-review` records each with `kpi.py reuse-finding`; `bin/kpi.py reuse` → `findingsPerPr`, recorded as `t=reuse-findings` |
| Ask coverage | Asks whose intended outcome was observed in real use before close / asks declared done | = 100% | `bin/kpi.py units` → `outcomes.observedBeforeCloseRatio`, intent-ledger per-ask verdicts joined to private `outcome`/`observe` records; the observed-outcome hand-back check in `bin/obligations.py` |
| Quality | Asks reopened after close because the intended outcome did not hold | = 0 | same → `outcomes.asksReopenedAfterClose`; missed observations reopen the repair and end-of-session learning repairs this first |
| Ask coverage | Asks closed by a reconcile without their own verdict line | = 0 | the session itself: it compares every ask with the result before it finishes |
| Ask coverage | Re-ask rate: requests where Simon says an ask was missed ("you missed", "still missing", "I asked") | ≤ 0.02 | `bin/kpi.py`; the end-of-session learning repairs the cause |
| Ask coverage | Skill-routing miss rate: skills `bin/skill_match.py` matched to a request (named, description trigger, or a known-skipped shape) that neither ran nor stood in a worker's brief; a number to look at, it holds nothing | ≤ 0.05 | `hooks/task-intake.sh` names the skills that fit; `bin/kpi.py` measures it per session and per window |
| Ask coverage | Asks still open, not met or partly met when the archive line is given | = 0 | intent-ledger reconciliation and the close-session workflow verify each verdict; unresolved work remains in deferred next-input context |
| Ask coverage | Delegated (owned) clauses: open with no owner | = 0 | `bin/obligations.py` records ownership and supplies deferred next-input context |
| Ask coverage | Delegated clauses whose trigger fired (`when: landed\|ready\|merged`) still open at turn end | = 0 | same; the lander writes `landed` events |
| Ask coverage | Open delegated clause age, p90 hours (each overdue past its `within:`, default 4 h, is surfaced) | ≤ 8 | `obligations.py stats`, read by `kpi.py units` → `obligations` |
| Ask coverage | Delegated clauses closed with the owner's evidence (sha, #PR, link), per day | measured | same |
| Ask coverage | This session's open items (orders, hand-offs, own clauses) with no progress past 30 min, not acted on or marked blocked at turn end | = 0 | `bin/obligations.py` tracks age and supplies deduplicated deferred next-input context |
| Ask coverage | Replies promising a later check with no scheduled task or registered item that turn | = 0 | `bin/obligations.py` scheduled-task and promise tracking; deferred next-input context |
| Ask coverage | Asks closed with a verdict (done with evidence, dropped by Simon, superseded with a link) / asks typed, one row per ask in the ledger of ledgers | = 100% | `obligations.py stats` → `kpi.py units` → `obligations.askClosedRatio`; `obligations.py index` lists the open rows |
| Ask coverage | Asks open past their SLA (4 h) with no stated blocker; a `blocked` verdict pauses the timer | = 0 | same → `obligations.asksOpenPastSla` |
| Quality | Rework rate (keyword proxy, read beside the transcript): requests followed by a correction ("no", "you didn't", "still", "fix that") | ≤ 0.05 | `bin/kpi.py`; the end-of-session learning repairs the cause |
| Quality | Answer accuracy: requests whose answer was corrected after delivery (Simon's "wrong answer", "double check", "are you sure", or the agent's own "Correction:") / requests | ≤ 0.02 | `bin/kpi.py` → `quality.correctedAnswerRate`; `bin/answer_verification.py` silently saves a new call or step without a read for the next own turn (`references/research.md` § Verify before answering); the end-of-session learning repairs the worst class |
| Quality | Human steps asked of Simon later found unnecessary ("you may not need to sign in", a step taken off his list) | = 0 | same → `quality.unneededHumanSteps`; a missing vendor-docs read becomes a silent next-turn note; the step may already have reached him |
| Quality | Contract criteria failing on main | = 0 | `bin/config-land-check.py` |
| Quality | Config parts broken past 24 h with no repair or named blocker: a hook or MCP server that cannot start, crashes or is killed at its time limit, a part that runs and misses its outcome, a failed `com.agents.*` job | = 0 | `bin/config_health.py` (SessionStart line via `hooks/config-status.sh`; a scan starts every nightly run, which repairs `config` parts first) |
| Speed | Model turns per request, median / p90 | ≤ 5 / ≤ 30 | `bin/kpi.py` |
| Speed | Time-to-human-ready: Simon-blocking waits relayed without observing the deliverable's current state | = 0 | `worker_liveness.py report`; `references/parallelization.md` § Verify readiness before relaying a wait |
| Speed | Output tokens per request, median | down | `bin/kpi.py` (reported; load-independent effort) |
| Speed | Stop-hook blocks per request | ≤ 0.3 | `bin/kpi.py` counts native Stop summaries; `bin/obligations.py hook` holds only missing native human answers; outcome records surface on the next prompt |
| Speed | Polls of a background task's output | = 0 | `bin/kpi.py` → `speed.polls` |
| Speed | Stale items older than 1 h: background tasks with no output and no live wait beacon, stalled queue workers | = 0 | `bin/supervisor.py` (one reconcile pass per turn, reaper tick and Linux timer) proposes each stop or re-queue to its owning session, which applies it with a visible command; its `kpi.json` feeds the SessionStart line `hooks/config-status.sh` prints when missed |
| Speed | Repeated identical checks (same command, same inputs) | = 0 | `bin/kpi.py` → `speed.repeatedChecks` (the practice: an input-hash cache, as [Turborepo](https://turborepo.dev/docs/core-concepts/caching) and Nx do) |
| Speed | Config landing lag: a `config-update/*` branch's last commit to landed on origin/main, p90 minutes over 7 days | ≤ 30 | the one marshal (`bin/config_land_queue.py`) checks enqueued branches side by side, lands them one push at a time and records each lag; `config_land_queue.py lag` reports it; `hooks/config-status.sh` warns at SessionStart when a finished branch waits over 1 h |
| Speed | Minutes the first item waited for a machine, last day | = 0 | `bin/finish_time.py` summary per machine → `kpi.py day line` |
| Speed | Promised times past twice their measured sum, without a named step | = 0 | `finish_time.py timetable --at` refuses them |
| Business | Share of heavy-step time used by the first three items | up | `bin/finish_time.py` summary → `kpi.py day line` |
| Speed | Subagents per small request (≤ 5 edits) | ≤ 0.1 | quick-path routing in `hooks/task-intake.sh` |

Baseline (7 days to 2026-11-27, 947 requests): turns median 5 and p90 33, Stop blocks 0.98 per request, 79
polls, 0.38 subagents per small request. A transcript audit of 894 requests found background
verify/test subagents held 33% of active time and full-harness requests a 71-minute median.

## Guards

Simon, 30 Dec 2026: guards are "almost always bad".

- DO give the goal and its reason, and let the agent judge the case.
- DO add a guard only when the harm really happened, can't be undone, and an agent holding the reason still got it wrong. Otherwise repair the cause or write the goal down.
- DO treat "repair" or "remove" as the full lesson; taking a guard or a rule text out needs one line of reason.
- A guard leaves by itself in the nightly run: more than 1 in 10 judged stops wrong (under 10 judged: more wrong than right), read by the night or by two sessions. The morning line names it. Only stops it had count, never quiet days.
- Hard stops never leave: lost data, money, access and secrets, production, messages to people, his merge word.
- The number is good work stopped by our own guards, goal 0, and per guard the share of its judged stops that were right (`bin/guard_precision.py report`). It is shown and refuses nothing.

## Units

Each automated unit keeps its own record; `python3 ~/.agents/bin/kpi.py units [--days 7] [--with-gh]`
reads them all into one view, so the end-of-session learning judges every unit and the whole together and
never trades one unit's SLI for another's.

| Unit | SLI | SLO | Record |
|---|---|---|---|
| Whole system | PR opened to merged, median hours, finish-line merges (proxy for ask to merged and verified) | down | `kpi.py units --with-gh` |
| Finish line | Verdicts later wrong (reverted, reopened, merged after a FLAG) | ≤ 0.05 | `state/finish-line-verdicts.jsonl` |
| Post-deploy loop | Follow-up fix rounds per merged outcome; a fourth is a FLAG | ≤ 3 | follow-up verdicts, reason `follow-up of #N, round R` |
| Placement | Machines mostly idle while another machine's task waited | = 0 | `state/orchestrator-log.jsonl` |
| Rebalancing | Accepted moves whose end-to-end completion exceeds the stay estimate | ≤ 0.2 | `state/orchestrator-log.jsonl`, joined by decision ID; `machine_allocator.py rebalance-finish` |
| Rebalancing | Further running moves while an accepted move lacks its outcome, or last five completions took more total seconds than staying | = 0 | `machine_allocator.py` migration admission; queued placement remains available |
| Own cost | Our own hooks, timers and background programs: share of each machine's processor, day average | ≤ 0.1 | the fleet reading, shown in `kpi.py day line`; until that carries it, measured by hand |
| Admission | Hours heavy steps waited for a slot, per week | down | `state/local-capacity/telemetry.jsonl` |
| Split or whole | Default chosen from at least 3 clean runs of each mode | measured | `machine_allocator.py recommend` |
| Role settings | Worker runs whose recorded model tier or effort differs from their role's setting at launch | = 0 | `kpi.py models` → `settingDrift`; recorded nightly as `t=model-kpi` |
| Role settings | Rework and incomplete rates of a changed setting against the one it replaced, same role and stratum | never worse: revert at 10+ runs a side with p ≤ 0.05, or 20+ and 10 points | same → `verdicts`; `contracts/model_policy.json` `history` keeps before, after and evidence |
| State retention | Active intent ledger bytes per repo once only protected entries remain | ≤ 1 MiB | `bin/state_retention.py`, run by every reaper sweep; `logs/state-retention.jsonl` |
| State retention | Bytes the decision hook injects per prompt with no new or ejected order | ≤ 300 | `bin/decision_ledger.py prompt_text`; `state_retention.py measure` |
| Load balancing | Seconds a live item (Simon waiting on it now) sat before an agent acknowledged it or it was re-routed, max per session | ≤ 120 | `machine_allocator.py route`/`ack`/`live-check` rows; `orchestrator_log.lb_metrics` → `kpi.py session` and `units` → `loadBalancing` |
| Load balancing | Idle-capacity minutes: a machine free with its reserve slot while work sat parked, per session | ≤ 10 | `cap` rows from `place`, `fill` and `status`; same |
| Load balancing | Overload minutes: a machine thrashing or overloaded, per session | ≤ 15 | same |
| Merge orders | Minutes from his first order for a PR to its merge as the ledger saw it, median and longest | down | the decision ledger; `kpi.py units` → `mergeOrders` |
| Merge orders | Ordered PRs with no live worker and no queue row past 10 minutes: now, and caught in the window | = 0 | `lost_machine.py` state and its `ordered-unowned` rows in `state/orchestrator-log.jsonl`; same |
| Merge orders | Orders he typed again for a PR before it merged (over 2 minutes apart, no hold between) | = 0 | the decision ledger; same |
| Orchestrator | Per day of its own transcript: production reads, messages it sent to anyone but Simon, a Sub-orchestrator or the Reviewer, and hook rows of another area | = 0 each | `kpi.py orchestrator-day --record` nightly → `t=orchestrator-day` rows in `state/orchestrator-log.jsonl`; `kpi.py units` → `orchestratorDays`, read by the end-of-session learning |
| Orchestrator | Lines and tool calls shown between Simon's message and its answer, median per message | down | same rows, `linesToAnswerMedian` |
| Review belt | Simon's idle wait between belt items (his `finished` to the next `served`), max seconds | ≤ 60 | `orchestrator_log.py belt` rows; `kpi.py units` → `reviewBelt` |
| Review belt | Priority inversions: an item served while a higher-priority one was ready | = 0 | same rows |
| Review belt | Lead time, first ready to merged, median hours: priority 1 vs the rest | top < rest, both down | same rows |
| Learning | Lag: age of the oldest ended session no learning covers, across every source (local and remote Claude, local and remote Codex, Herdr, config lessons), as [SQS ApproximateAgeOfOldestMessage](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-available-cloudwatch-metrics.html) | ≤ 2 days | `nightly_learning.py status` → `lag`; SessionStart prints `LEARNING LAG` past it; a lagging run takes catch-up caps and repeats batches until 07:00 |
| Learning | Pending: ended Claude sessions with no learning record (`session_learning.py pending`) | ≤ 50 | same line; the reaper retains each until it is covered |
| Learning | Sessions lost unlearned (deleted before a record) | = 0 | every reaper path gates on `session_learning.covered`; `LEARNING LAG` warns at 60 days, before Claude Code's 90-day `cleanupPeriodDays` |

**Flow, not utilization.** The review belt is measured as a flow, as delivery research does. DORA's
lead time for changes, commit to production, rises when "code waits in review queues"
([GitLab DORA metrics](https://docs.gitlab.com/user/analytics/dora_metrics), [dora.dev](https://dora.dev/guides/dora-metrics/)).
Kanban's flow metrics (lead time, throughput, WIP) are tied together by Little's law
([Businessmap](https://businessmap.io/continuous-flow/littles-law)), and cost of delay orders the queue,
as in WSJF ([SAFe](https://framework.scaledagile.com/wsjf/)). Kingman's formula shows queue wait growing without bound as utilization nears 100%
([Kingman's formula](https://en.wikipedia.org/wiki/Kingman%27s_formula)), so a worker machine is filled to about 90% of its processor
and the Mac he works at stays well under that (his order, 31 Dec 2026).

## How the config steers toward them

- **Every landing says which goal it serves and what it makes worse, its own running cost included,** in plain words in its commit text. Its reader judges it
  against the whole list.
- **The end-of-session learning measures, then repairs.** `bin/kpi.py session <sid> --record` appends
  the session to `state/kpi-history.jsonl`; `bin/kpi.py trend` shows each SLI against its SLO.
  `/sk:agent-config-self-optimize-analysis-after-run` first repairs missed intended-outcome or recurrence SLOs from `kpi.py units`, then ranks findings by KPI (coverage, then quality,
  then speed), repairs the SLO furthest from target first, and proposes nothing that worsens coverage
  or quality.
- **Size the work and the effort to the task.** A Light change or a follow-up takes the quick path:
  no spine skill, no subagent, one test run (`references/testing-strategy.md` § Quick path). Standard
  and Deep work runs the full harness; delegated checks run on the small model tier.
- **Verify once.** Checks run once on the converged head, never after every edit.

Product merge ratios use the common contiguous interval covered by every registered repository and verified viewer. The inventory reports its observed cutoff, the unread tail and stale or missing scopes. Native acquisition covers viewer-authored merges plus individually verified tracked PRs. Merges by other authors outside that tracked set have unknown coverage. Real-use timing counts source and detection time against each window deadline. `completedByFinalDeadline` separately counts landings whose required readings arrived before the overall deadline.
