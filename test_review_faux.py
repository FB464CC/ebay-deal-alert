import pytest
import vinted_fast as f
@pytest.mark.parametrize('title', ['Canali real leather jacket not faux leather', 'Canali real leather jacket NOT faux leather'])
def test_not_faux(title):
    assert f._menswear_shape_reason({'title':title,'size':'L','price':{'value':10}},'canali','other') is None
