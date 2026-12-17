"""Tests for cleaning radio streamtitle."""

from music_assistant.helpers.util import clean_stream_title, parse_station_stream_title


def test_cleaning_streamtitle() -> None:
    """Tests for cleaning radio streamtitle."""
    tstm = "Thirty Seconds To Mars - Closer to the Edge"
    advert = "Advert"

    line = "Advertisement_Start_Length=00:00:29.960"
    stream_title = clean_stream_title(line)
    assert stream_title == advert

    line = "Advertisement_Stop"
    stream_title = clean_stream_title(line)
    assert stream_title == advert

    line = "START_AD_BREAK_6000"
    stream_title = clean_stream_title(line)
    assert stream_title == advert

    line = "STOP ADBREAK 1"
    stream_title = clean_stream_title(line)
    assert stream_title == advert

    line = "AD 2"
    stream_title = clean_stream_title(line)
    assert stream_title == advert

    line = 'title="Thirty Seconds To Mars - Closer to the Edge",artist="Thirty Seconds To Mars - Closer to the Edge",url="https://nowplaying.scahw.com.au/c/fd8ee07bed6a5e4e9824a11aa02dd34a.jpg?t=1714568458&l=250"'
    stream_title = clean_stream_title(line)
    assert stream_title == tstm

    line = 'title="https://listenapi.planetradio.co.uk/api9.2/eventdata/247801912",url="https://listenapi.planetradio.co.uk/api9.2/eventdata/247801912"'
    stream_title = clean_stream_title(line)
    assert stream_title == ""

    line = 'title="Thirty Seconds To Mars - Closer to the Edge https://nowplaying.scahw.com.au/",artist="Thirty Seconds To Mars - Closer to the Edge",url="https://nowplaying.scahw.com.au/c/fd8ee07bed6a5e4e9824a11aa02dd34a.jpg?t=1714568458&l=250"'
    stream_title = clean_stream_title(line)
    assert stream_title == tstm

    line = 'title="Closer to the Edge",artist="Thirty Seconds To Mars",url="https://nowplaying.scahw.com.au/c/fd8ee07bed6a5e4e9824a11aa02dd34a.jpg?t=1714568458&l=250"'
    stream_title = clean_stream_title(line)
    assert stream_title == tstm

    line = 'title="Thirty Seconds To Mars - Closer to the Edge"'
    stream_title = clean_stream_title(line)
    assert stream_title == tstm

    line = "Thirty Seconds To Mars - Closer to the Edge https://nowplaying.scahw.com.au/"
    stream_title = clean_stream_title(line)
    assert stream_title == tstm

    line = "Lonely Street  By: Andy Williams - WALMRadio.com"
    stream_title = clean_stream_title(line)
    assert stream_title == "Andy Williams - Lonely Street"

    line = "Bye Bye Blackbird  By: Sammy Davis Jr. - WALMRadio.com"
    stream_title = clean_stream_title(line)
    assert stream_title == "Sammy Davis Jr. - Bye Bye Blackbird"

    line = (
        "Asha Bhosle, Mohd Rafi (mp3yaar.com) - Gunguna Rahe Hain Bhanwre - Araadhna (mp3yaar.com)"
    )
    stream_title = clean_stream_title(line)
    assert stream_title == "Asha Bhosle, Mohd Rafi - Gunguna Rahe Hain Bhanwre - Araadhna"

    line = "Mohammed Rafi(Jatt.fm) - Rang Aur Noor Ki Baraat (Ghazal)(Jatt.fm)"
    stream_title = clean_stream_title(line)
    assert stream_title == "Mohammed Rafi - Rang Aur Noor Ki Baraat (Ghazal)"


def test_cleaning_streamtitle_german_format() -> None:
    """Test normalisation of the German "Track" von Artist format."""
    line = '"Cornflake Girl" von Tori Amos'
    stream_title = clean_stream_title(line)
    assert stream_title == "Tori Amos - Cornflake Girl"

    line = '"Closer to the Edge" von "Thirty Seconds To Mars"'
    stream_title = clean_stream_title(line)
    assert stream_title == "Thirty Seconds To Mars - Closer to the Edge"


def test_cleaning_streamtitle_english_format() -> None:
    """Test normalisation of the English "Track" by Artist from "Album" format."""
    line = '"Nickel Wound" by Texas Is The Reason from "Do You Know Who You Are?"'
    assert clean_stream_title(line) == "Texas Is The Reason - Nickel Wound"

    # album is optional
    line = '"Cornflake Girl" by Tori Amos'
    assert clean_stream_title(line) == "Tori Amos - Cornflake Girl"


def test_cleaning_streamtitle_radiomediaset_format() -> None:
    """Test normalisation of the Italian RadioMediaset "Artist~Track~Album~..." format."""
    line = "ALICE IN CHAINS~MAN IN THE BOX~FACELIFT~1990~~284~2026-10-28T10:00:00~Virgin Radio"
    assert clean_stream_title(line) == "ALICE IN CHAINS - MAN IN THE BOX"


def test_cleaning_streamtitle_iheart_cart_format() -> None:
    """Test normalisation of the iHeartRadio 'Artist - text="Track" song_spot=...' cart."""
    line = (
        'Harry Connick, Jr. - text="Let It Snow! Let It Snow! Let It Snow!" song_spot="M" '
        'MediaBaseId="1155499" itunesTrackId="0" amgTrackId="-1" amgArtistId="0" '
        'TAID="41411" TPID="1801839" cartcutId="0804824001" amgArtworkURL="" '
        'length="00:02:25" unsID="-1" spotInstanceId="-1"'
    )
    assert clean_stream_title(line) == (
        "Harry Connick, Jr. - Let It Snow! Let It Snow! Let It Snow!"
    )

    # a station ID keeps the station name intact
    line = (
        'Variety from the 80s, 90s and today! - text="97.1WASH" song_spot="T" '
        'MediaBaseId="0" itunesTrackId="0" amgTrackId="0" amgArtistId="0" TAID="0" '
        'TPID="0" cartcutId="0" amgArtworkURL="" length="00:00:00" unsID="0" '
        'spotInstanceId="-1"'
    )
    assert clean_stream_title(line) == "Variety from the 80s, 90s and today! - 97.1WASH"

    # an ad break is an advert
    line = ' - text="Spot Block" amgTrackId="9876543" length="00:10:47.349" show=""'
    assert clean_stream_title(line) == "Advert"

    # an ordinary title holding text= is not the cart
    assert parse_station_stream_title('Artist - text="Song"') is None


def test_parse_station_stream_title() -> None:
    """Test structured parsing of station stream titles, including album extraction."""
    # English format with album
    assert parse_station_stream_title(
        '"Nickel Wound" by Texas Is The Reason from "Do You Know Who You Are?: '
        'The Complete Collection"'
    ) == (
        "Nickel Wound",
        "Texas Is The Reason",
        "Do You Know Who You Are?: The Complete Collection",
    )

    # English format without album
    assert parse_station_stream_title('"Cornflake Girl" by Tori Amos') == (
        "Cornflake Girl",
        "Tori Amos",
        None,
    )

    # "by" and "from" appearing inside the artist name must not be mis-split
    assert parse_station_stream_title('"Romeo" by Death From Above 1979 from "Heads Up"') == (
        "Romeo",
        "Death From Above 1979",
        "Heads Up",
    )
    assert parse_station_stream_title('"Romeo" by Death From Above 1979') == (
        "Romeo",
        "Death From Above 1979",
        None,
    )

    # German format yields no album
    assert parse_station_stream_title('"Cornflake Girl" von Tori Amos') == (
        "Cornflake Girl",
        "Tori Amos",
        None,
    )

    # RadioMediaset fields, as Virgin Radio Italy sends them
    assert parse_station_stream_title(
        "NOAH KAHAN~DOORS~THE GREAT DIVIDE~2026~~225~2026-10-29T04:28:11~"
        "2026-10-29T04:28:11~Virgin Radio"
    ) == ("DOORS", "NOAH KAHAN", "THE GREAT DIVIDE")
    assert parse_station_stream_title("ALICE IN CHAINS~MAN IN THE BOX~~1990~~284") == (
        "MAN IN THE BOX",
        "ALICE IN CHAINS",
        None,
    )

    # a lone "~" in a title is not the RadioMediaset format
    assert parse_station_stream_title("Artist - Song ~ Live") is None

    # conventional "Artist - Track" is not a station format
    assert parse_station_stream_title("Tori Amos - Cornflake Girl") is None
