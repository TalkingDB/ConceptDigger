"""Synonym cleaning applied before synonyms are stored (concept_digger/hydration.py). The
examples are real values from Food_ingredients, Food_additives and Flavors digs."""
import pytest

from concept_digger.hydration import clean_alt_names, keep_redirect


@pytest.mark.parametrize("raw, expected", [
    ("* canarium edule\n* canarium saphu", ["canarium edule", "canarium saphu"]),
    ("sambusa, samusa, samose", ["sambusa", "samusa", "samose"]),
    ("mekitsa/ mekike", ["mekitsa", "mekike"]),
    ("Typha gracilis (Rchb.)", ["typha gracilis"]),
    ("cinnamomum burmanni var. chinense", ["cinnamomum burmanni"]),
    ("sorghum saccharatum  pers. nom. illeg.", ["sorghum saccharatum"]),
    ("lagenaria siceraria f. depressa ( m.hiroe)", ["lagenaria siceraria"]),
    # left alone: no list separator, no author, parentheses not at the end after a space
    ("1,2-propanediol", ["1,2-propanediol"]),
    ("iron(II) sulfate", ["iron(ii) sulfate"]),
    ("St. John's wort", ["st. john's wort"]),
    ("Mercury", ["mercury"]),
])
def test_alt_names_are_split_and_stripped(raw, expected):
    assert clean_alt_names([raw]) == expected


@pytest.mark.parametrize("page, redirect", [
    ("Macrogol", "atcvet code qa06ad15"),
    ("Ammonium_chloride", "atc code g04ba01"),
    ("General_Mills", "former brands of general mills"),
    ("Chardonnay", "moulin (grape)"),
    ("Cape_Codder_(cocktail)", "madras (beverage)"),
    ("List_of_mango_cultivars", "anwar ratul"),
])
def test_junk_redirects_are_dropped(page, redirect):
    assert not keep_redirect(page, redirect)


@pytest.mark.parametrize("page, redirect", [
    ("Argon", "element 18"),
    ("Snow_cone", "snocone"),
    ("Citric_acid", "e330"),
    ("Potassium_ferrocyanide", "potassium hexacyanoferrate(ii)"),
])
def test_other_redirects_are_kept(page, redirect):
    assert keep_redirect(page, redirect)
