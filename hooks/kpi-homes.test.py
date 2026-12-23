#!/usr/bin/env python3
"""KPI instructions retain real full-rule homes, including three planted faults."""
import copy
import importlib.util
from pathlib import Path
import re
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'contracts'))
from config_contracts import KPI_HOMES

spec = importlib.util.spec_from_file_location('config_contract_suite', ROOT / 'hooks/config-contract.test.py')
suite = importlib.util.module_from_spec(spec)
spec.loader.exec_module(suite)


class KpiHomeTests(unittest.TestCase):
    def test_every_current_instruction_has_all_its_named_homes(self):
        self.assertEqual(suite.kpi_home_problems((ROOT / 'KPIS.md').read_text()), [])

    def test_deleting_a_valid_pointer_is_red(self):
        text = (ROOT / 'KPIS.md').read_text()
        pointer = next(home for homes in KPI_HOMES['Ask coverage'].values() for home in homes
                       if home.startswith('`rules/process.md` § Prove every point'))
        self.assertEqual(text.count('; ' + pointer), 2)  # KPI 1 and KPI 6 both need it.
        changed = text.replace('; ' + pointer, '', 1)
        problems = suite.kpi_home_problems(changed)
        self.assertTrue(any('Ask coverage: home absent' in problem and 'Prove every point' in problem for problem in problems), problems)
        self.assertEqual(suite.kpi_pointers_lost(changed), [])  # Every remaining pointer resolves.

    def test_an_added_instruction_without_a_mapping_is_red(self):
        text = (ROOT / 'KPIS.md').read_text().replace('   Added 23 Dec 2026:\n',
            '   Added 23 Dec 2026:\n   - DO preserve the planted unmapped acceptance point.\n', 1)
        problems = suite.kpi_home_problems(text)
        self.assertTrue(any('instruction has no home' in problem and 'planted unmapped' in problem for problem in problems), problems)
        self.assertEqual(suite.kpi_pointers_lost(text), [])

    def test_a_misspelled_section_is_red_even_when_the_pointer_matches_it(self):
        text = (ROOT / 'KPIS.md').read_text()
        homes = copy.deepcopy(KPI_HOMES)
        words = next(iter(homes['Ask coverage']))
        target = homes['Ask coverage'][words][0]
        wrong = target.replace('Prove every point', 'Prove every piont')
        self.assertNotEqual(target, wrong)
        homes['Ask coverage'][words] = tuple(wrong if home == target else home for home in homes['Ask coverage'][words])
        problems = suite.kpi_home_problems(text.replace(target, wrong), homes)
        self.assertTrue(any('home section does not exist' in problem and 'Prove every piont' in problem for problem in problems), problems)

    def test_a_home_on_another_kpi_does_not_cover_this_kpi(self):
        text = (ROOT / 'KPIS.md').read_text()
        pointer = next(home for homes in KPI_HOMES['Ask coverage'].values() for home in homes
                       if home.startswith('`rules/process.md` § Prove every point'))
        self.assertTrue(any('Ask coverage: home absent' in problem for problem in suite.kpi_home_problems(text.replace('; '+pointer, '', 1))))

    def test_a_semicolon_in_a_section_title_is_not_a_pointer_separator(self):
        value = '`references/config-writing-standard.md` § Reference a config part; never re-explain it'
        self.assertEqual(suite.kpi_rule_pointers(value), [('references/config-writing-standard.md', ['Reference a config part; never re-explain it'])])

    def test_a_comma_in_one_section_is_not_a_section_list(self):
        value = '`rules/engineering-standards.md` § Choose mainstream, widely-adopted tools'
        self.assertEqual(suite.kpi_rule_pointers(value), [('rules/engineering-standards.md', ['Choose mainstream, widely-adopted tools'])])
        self.assertEqual(suite.kpi_rule_pointers('`references/testing-strategy.md` §§ Quick path, Double tap'),
                         [('references/testing-strategy.md', ['Quick path', 'Double tap'])])


if __name__ == '__main__':
    unittest.main()
