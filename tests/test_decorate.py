"""Ad notice box and image captions."""

from app.processor import PostData


def html(md, tmp_path):
    return PostData({"title": "t", "slug": "t"}, md, tmp_path).get_html_content()


def test_notice_gets_class_once(tmp_path):
    out = html("この記事には広告リンクが含まれます。\n\n本文", tmp_path)
    assert '<p class="keto-pr">この記事には広告リンクが含まれます。</p>' in out
    assert out.count("keto-pr") == 1


def test_italic_line_under_image_is_caption(tmp_path):
    out = html("![麺](images/a.jpg)\n*焼きそば風。[紀文](https://example.com)*\n\n次の段落", tmp_path)
    assert "<figure" in out and "<figcaption>焼きそば風。<a" in out
    assert "<p>次の段落</p>" in out and "<em>" not in out


def test_plain_paragraph_under_image_is_not_caption(tmp_path):
    out = html("![麺](images/a.jpg)\n\n普通の段落\n\n*強調だけの段落*", tmp_path)
    assert "<figure" not in out and "<em>強調だけの段落</em>" in out


def test_article_without_either_is_unchanged(tmp_path):
    assert html("本文 *強調* です", tmp_path) == "<p>本文 <em>強調</em> です</p>"
