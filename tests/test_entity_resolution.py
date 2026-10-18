import pytest

from codepulse.entities import exact_candidates, mentions, resolve_places


@pytest.mark.parametrize('name,other', [('玉林', '榆林'), ('绵阳', '绵竹'), ('README.md', 'README.mdx'),
                                       ('config.yaml', 'config.yml'), ('GPT-5.6', 'GPT-5.6-mini')])
def test_similar_names_are_not_aliases(name, other):
    candidates = [{'name': other}, {'name': name}]
    assert exact_candidates(name, candidates) == [{'name': name}]
    assert not mentions(f'请检查 {other}。', name)
    assert mentions(f'请检查 {name}。', name)


def test_aliases_must_be_explicit_and_case_is_preserved():
    assert exact_candidates('CP', [{'name': 'CodePulse', 'aliases': ['CP']}])
    assert not exact_candidates('readme.md', [{'name': 'README.md'}])


def place(name='玉林', province='广西', lat=22.65, **more):
    return dict(name=name, admin1=province, latitude=lat, longitude=110.18, **more)


def test_hanzi_and_administrative_suffix_are_matched_before_province():
    result = resolve_places('玉林市', '广西', [place('榆林', '陕西'), place('桂林'), place(admin1_unused='x')])
    assert [r['name'] for r in result] == ['玉林']
    assert not resolve_places('玉林', '广西', [place('桂林')])


def test_true_homonyms_are_preserved_even_inside_one_province():
    a, b = place(admin2='甲县'), place(lat=23.0, admin2='乙县')
    assert resolve_places('玉林', '广西', [a, a, b]) == [a, b]


def test_invalid_or_foreign_candidates_cannot_supply_coordinates():
    assert resolve_places('玉林', '', [None, place(country_code='MY'), place(lat=float('nan')), place(lat=200)]) == []
