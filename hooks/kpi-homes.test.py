#!/usr/bin/env python3
"""KPI lines retain exact, populated homes; planted omissions must be refused."""
import copy
import importlib.util
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'contracts'))
from config_contracts import KPI_HOMES

spec = importlib.util.spec_from_file_location('config_contract_suite', ROOT / 'hooks/config-contract.test.py')
suite = importlib.util.module_from_spec(spec)
spec.loader.exec_module(suite)


def required(goal, prefix):
    return next(entry['home'] for values in KPI_HOMES[goal].values() for entry in values
                if entry['home'].startswith(prefix))


class KpiHomeTests(unittest.TestCase):
    def test_every_current_instruction_and_example_has_populated_exact_homes(self):
        self.assertEqual(suite.kpi_home_problems((ROOT / 'KPIS.md').read_text()), [])

    def test_deleting_a_valid_pointer_is_red(self):
        text = (ROOT / 'KPIS.md').read_text()
        pointer = required('Ask coverage', '`rules/process.md` § Prove every point')
        changed = text.replace('; ' + pointer, '', 1)
        problems = suite.kpi_home_problems(changed)
        self.assertTrue(any('Ask coverage: exact section home absent' in p and 'Prove every point' in p for p in problems), problems)
        self.assertEqual(suite.kpi_pointers_lost(changed), [])

    def test_an_added_instruction_without_a_mapping_is_red(self):
        text = (ROOT / 'KPIS.md').read_text().replace('   Added 23 Dec 2026:\n',
            '   Added 23 Dec 2026:\n   - DO preserve the planted unmapped acceptance point.\n', 1)
        problems = suite.kpi_home_problems(text)
        self.assertTrue(any('instruction has no home' in p and 'planted unmapped' in p for p in problems), problems)
        self.assertEqual(suite.kpi_pointers_lost(text), [])

    def test_a_misspelled_section_is_red_even_when_its_pointer_matches(self):
        text = (ROOT / 'KPIS.md').read_text()
        homes = copy.deepcopy(KPI_HOMES)
        entry = next(iter(homes['Ask coverage'].values()))[0]
        target = entry['home']
        entry['home'] = target.replace('Prove every point', 'Prove every piont')
        self.assertNotEqual(target, entry['home'])
        problems = suite.kpi_home_problems(text.replace(target, entry['home']), homes)
        self.assertTrue(any('home section does not exist' in p and 'Prove every piont' in p for p in problems), problems)

    def test_another_kpis_pointer_does_not_cover_this_kpi(self):
        text = (ROOT / 'KPIS.md').read_text()
        pointer = required('Ask coverage', '`rules/process.md` § Prove every point')
        self.assertTrue(any('Ask coverage: exact section home absent' in p for p in suite.kpi_home_problems(text.replace('; '+pointer, '', 1))))

    def test_a_whole_file_pointer_does_not_cover_a_missing_section_pointer(self):
        text = (ROOT / 'KPIS.md').read_text()
        pointer = required("Written in the config's language", '`references/config-writing-standard.md` § Reference a config part')
        self.assertIn('Full rules: `references/config-writing-standard.md`;', text)
        self.assertIn(', Reference a config part', text)
        problems = suite.kpi_home_problems(text.replace(', Reference a config part', '', 1))
        self.assertTrue(any("Written in the config's language: exact section home absent" in p and 'Reference a config part' in p for p in problems), problems)

    def test_deleted_rule_text_under_an_unchanged_heading_is_red(self):
        path = 'rules/process.md'
        text = (ROOT / path).read_text()
        phrase = 'No reading is not a good reading.'
        self.assertEqual(text.count(phrase), 1)
        problems = suite.kpi_home_problems((ROOT / 'KPIS.md').read_text(), texts={path:text.replace(phrase, '', 1)})
        self.assertTrue(any('home phrase absent from its section' in p and 'Run to completion' in p for p in problems), problems)

    def test_rule_moved_under_another_existing_heading_is_red(self):
        path = 'rules/process.md'
        phrase = 'No reading is not a good reading.'
        text = (ROOT / path).read_text().replace(phrase, '', 1)+'\n'+phrase+'\n'
        self.assertIn(phrase, text)
        problems = suite.kpi_home_problems((ROOT / 'KPIS.md').read_text(), texts={path:text})
        self.assertTrue(any('home phrase absent from its section' in p and 'Run to completion' in p for p in problems), problems)

    def test_a_kpi_self_home_requires_its_number_definition_or_quote_reason(self):
        homes = copy.deepcopy(KPI_HOMES)
        entry = next(e for values in homes['Ask coverage'].values() for e in values if e['home']=='KPIS.md')
        entry.pop('reason')
        problems = suite.kpi_home_problems((ROOT / 'KPIS.md').read_text(), homes)
        self.assertTrue(any('KPI home needs number, definition or quote reason' in p for p in problems), problems)

    def test_only_an_example_may_stay_in_the_kpi_file_as_a_definition(self):
        self.assertEqual(suite.kpi_home_problems((ROOT / 'KPIS.md').read_text(), KPI_HOMES), [])
        for kind in ('DO ', "DON'T ", 'TEST:'):
            homes = copy.deepcopy(KPI_HOMES)
            goal, words = next((g, w) for g, rows in homes.items() for w in rows if w.startswith(kind))
            homes[goal][words] = ({'home': 'KPIS.md', 'reason': 'definition'},)
            problems = suite.kpi_home_problems((ROOT / 'KPIS.md').read_text(), homes)
            self.assertTrue(any("not the reason 'definition'" in p and words in p for p in problems), problems)

    def test_a_deleted_line_is_red_though_its_neighbour_stays(self):
        path = 'references/config-writing-standard.md'
        text = (ROOT / path).read_text()
        for line in ("DON'T copy a rule into a second place, or leave a shorter copy that passes for the whole rule.\n",
                     "TEST: rules written out in full in two places = 0;"):
            self.assertEqual(text.count(line), 1)
            problems = suite.kpi_home_problems((ROOT / 'KPIS.md').read_text(), texts={path: text.replace(line, '')})
            self.assertTrue(any('home phrase absent' in p and 'Reference a config part' in p for p in problems), problems)

    def test_an_unmapped_example_is_red(self):
        text = (ROOT / 'KPIS.md').read_text().replace('   Added 23 Dec 2026:\n',
            '   Added 23 Dec 2026:\n   - EXAMPLE: a planted example is part of the coverage denominator.\n', 1)
        problems = suite.kpi_home_problems(text)
        self.assertTrue(any('instruction has no home' in p and 'planted example' in p for p in problems), problems)

    def test_a_deleted_example_cannot_leave_a_stale_mapping(self):
        words = next(words for words in KPI_HOMES['Ask coverage'] if words.startswith('EXAMPLE:'))
        text = (ROOT / 'KPIS.md').read_text().replace('   - '+words+'\n','',1)
        self.assertTrue(any('stale home mapping' in p and words in p for p in suite.kpi_home_problems(text)))

    def test_a_missing_home_phrase_cannot_pass_on_its_heading(self):
        homes = copy.deepcopy(KPI_HOMES)
        next(iter(homes['Ask coverage'].values()))[0].pop('phrase')
        self.assertTrue(any('home phrase absent from its section' in p for p in suite.kpi_home_problems((ROOT / 'KPIS.md').read_text(), homes)))

    def test_an_ambiguous_short_section_pointer_is_red(self):
        text = (ROOT / 'KPIS.md').read_text()
        self.assertIn('§§ Phase 2, Phase 3, Phase 5, Phase 6', text)
        changed = text.replace('§§ Phase 2, Phase 3, Phase 5, Phase 6', '§§ Phase, Phase 3, Phase 5, Phase 6', 1)
        self.assertTrue(any('ambiguous section pointer' in p for p in suite.kpi_home_problems(changed)))
        self.assertTrue(any('Phase' in p for p in suite.kpi_pointers_lost(changed)))

    def test_a_unique_short_start_resolves_to_the_whole_heading(self):
        text = '## Regression check: prove existing paths\nA rule.\n## Other\nAnother rule.\n'
        self.assertEqual([hit[2] for hit in suite.kpi_section_matches(text, 'Regression check')],
                         ['Regression check: prove existing paths'])

    def test_a_comma_in_one_section_is_not_a_section_list(self):
        value = '`rules/engineering-standards.md` § Choose mainstream, widely-adopted tools'
        self.assertEqual(suite.kpi_rule_pointers(value), [('rules/engineering-standards.md', ['Choose mainstream, widely-adopted tools'])])
        self.assertEqual(suite.kpi_rule_pointers('`references/testing-strategy.md` §§ Quick path, Double tap'),
                         [('references/testing-strategy.md', ['Quick path','Double tap'])])

    def test_a_semicolon_in_a_section_is_not_a_pointer_separator(self):
        value = '`references/config-writing-standard.md` § Reference a config part; never re-explain it'
        self.assertEqual(suite.kpi_rule_pointers(value), [('references/config-writing-standard.md', ['Reference a config part; never re-explain it'])])


if __name__ == '__main__':
    unittest.main()
