import vinted_fast as f

def test_french_jacket_mentioning_glasses():
    assert f._menswear_shape_reason({'title':'Tom Ford veste avec lunettes','size':'L','price':{'value':10}},'tom ford','other') is None
