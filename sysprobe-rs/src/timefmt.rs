//! RFC3339 与 Unix 时间戳之间的 UTC 转换。
//!
//! 标准库的本地时间格式化需要额外的 libc 接口；这里用公历日期算法直接
//! 计算 UTC 秒数，保证日志时间不受机器本地时区和 unsafe 代码影响。

/// 把 Unix 秒数格式化为显式 UTC 偏移的 RFC3339 字符串。
///
/// `epoch_secs` 是自 1970-01-01T00:00:00Z 起的秒数；返回 `+00:00` 结尾的
/// RFC3339 文本。该函数对负时间戳也有效，不涉及可能失败的系统调用。
pub fn rfc3339_utc(epoch_secs: i64) -> String {
    let days = epoch_secs.div_euclid(86_400);
    let day_seconds = epoch_secs.rem_euclid(86_400);
    let (year, month, day) = civil_from_days(days);
    let hour = day_seconds / 3_600;
    let minute = day_seconds % 3_600 / 60;
    let second = day_seconds % 60;
    format!("{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}+00:00")
}

/// 解析支持时区偏移的 RFC3339 秒级时间。
///
/// `s` 接受 `T/t` 或空格分隔日期时间、可选小数秒，以及 `Z/z` 或 `±HH:MM`；
/// 成功返回 Unix 秒数（小数部分截断），语法或日期无效时返回 `None`。
pub fn parse_rfc3339(s: &str) -> Option<i64> {
    let bytes = s.as_bytes();
    if bytes.len() < 20 {
        return None;
    }
    let year = parse_digits(bytes, 0, 4)? as i64;
    if bytes.get(4) != Some(&b'-') || bytes.get(7) != Some(&b'-') {
        return None;
    }
    let month = parse_digits(bytes, 5, 2)? as u32;
    let day = parse_digits(bytes, 8, 2)? as u32;
    if !matches!(bytes.get(10), Some(b'T' | b't' | b' '))
        || bytes.get(13) != Some(&b':')
        || bytes.get(16) != Some(&b':')
    {
        return None;
    }
    let hour = parse_digits(bytes, 11, 2)? as i64;
    let minute = parse_digits(bytes, 14, 2)? as i64;
    let second = parse_digits(bytes, 17, 2)? as i64;
    if hour > 23 || minute > 59 || second > 59 || !valid_date(year, month, day) {
        return None;
    }
    let mut index = 19;
    if bytes.get(index) == Some(&b'.') {
        index += 1;
        let fraction_start = index;
        while bytes.get(index).is_some_and(u8::is_ascii_digit) {
            index += 1;
        }
        if index == fraction_start {
            return None;
        }
    }
    let offset = match bytes.get(index) {
        Some(b'Z' | b'z') if index + 1 == bytes.len() => 0,
        Some(sign @ (b'+' | b'-'))
            if index + 6 == bytes.len() && bytes.get(index + 3) == Some(&b':') =>
        {
            let offset_hour = parse_digits(bytes, index + 1, 2)? as i64;
            let offset_minute = parse_digits(bytes, index + 4, 2)? as i64;
            if offset_hour > 23 || offset_minute > 59 {
                return None;
            }
            let magnitude = offset_hour * 3_600 + offset_minute * 60;
            if *sign == b'+' { magnitude } else { -magnitude }
        }
        _ => return None,
    };
    let days = days_from_civil(year, month, day);
    Some(days * 86_400 + hour * 3_600 + minute * 60 + second - offset)
}

/// 从指定位置读取固定长度十进制数字。
///
/// `bytes` 是 UTF-8 输入的字节视图，`start` 和 `len` 是 ASCII 数字区间；
/// 返回整数，越界或包含非数字时返回 `None`。
fn parse_digits(bytes: &[u8], start: usize, len: usize) -> Option<u32> {
    let slice = bytes.get(start..start + len)?;
    slice.iter().try_fold(0_u32, |value, byte| {
        byte.is_ascii_digit()
            .then(|| value * 10 + u32::from(byte - b'0'))
    })
}

/// 校验公历日期及闰年边界。
///
/// `year/month/day` 是拆出的公历年月日；仅真实存在的日期返回 true。
fn valid_date(year: i64, month: u32, day: u32) -> bool {
    if !(1..=12).contains(&month) {
        return false;
    }
    let leap = year % 4 == 0 && (year % 100 != 0 || year % 400 == 0);
    let max_day = match month {
        2 if leap => 29,
        2 => 28,
        4 | 6 | 9 | 11 => 30,
        _ => 31,
    };
    (1..=max_day).contains(&day)
}

/// 将公历年月日转换成距 1970-01-01 的天数。
///
/// `year/month/day` 是经过 valid_date 校验的公历日期；返回可正可负的日数。
fn days_from_civil(year: i64, month: u32, day: u32) -> i64 {
    let year = year - i64::from(month <= 2);
    let era = year.div_euclid(400);
    let year_of_era = year - era * 400;
    let shifted_month = i64::from(month) + if month > 2 { -3 } else { 9 };
    let day_of_year = (153 * shifted_month + 2) / 5 + i64::from(day) - 1;
    let day_of_era = year_of_era * 365 + year_of_era / 4 - year_of_era / 100 + day_of_year;
    era * 146_097 + day_of_era - 719_468
}

/// 将距 Unix epoch 的天数转换成公历年月日。
///
/// `days` 可以是负值；返回 `(year, month, day)`，供 UTC 格式化使用。
fn civil_from_days(days: i64) -> (i64, u32, u32) {
    let shifted = days + 719_468;
    let era = shifted.div_euclid(146_097);
    let day_of_era = shifted - era * 146_097;
    let year_of_era =
        (day_of_era - day_of_era / 1_460 + day_of_era / 36_524 - day_of_era / 146_096) / 365;
    let mut year = year_of_era + era * 400;
    let day_of_year = day_of_era - (365 * year_of_era + year_of_era / 4 - year_of_era / 100);
    let month_prime = (5 * day_of_year + 2) / 153;
    let day = day_of_year - (153 * month_prime + 2) / 5 + 1;
    let month = month_prime + if month_prime < 10 { 3 } else { -9 };
    year += i64::from(month <= 2);
    (year, month as u32, day as u32)
}

#[cfg(test)]
mod tests {
    use super::{parse_rfc3339, rfc3339_utc};

    /// 覆盖 epoch 零点和真实闰日，并验证指定时区可 roundtrip。
    #[test]
    fn known_epochs_and_roundtrip() {
        assert_eq!(rfc3339_utc(0), "1970-01-01T00:00:00+00:00");
        let leap_day = parse_rfc3339("2024-02-29T12:34:56Z").expect("有效闰日");
        assert_eq!(rfc3339_utc(leap_day), "2024-02-29T12:34:56+00:00");
        assert_eq!(parse_rfc3339("2024-02-29T17:34:56+05:00"), Some(leap_day));
        assert_eq!(parse_rfc3339("2024-02-29 12:34:56.25z"), Some(leap_day));
    }

    /// 无效日期、偏移和缺失时区不能被宽松解释。
    #[test]
    fn rejects_invalid_dates_and_offsets() {
        for input in [
            "2023-02-29T00:00:00Z",
            "2024-13-01T00:00:00Z",
            "2024-01-01T00:00:00",
            "2024-01-01T00:00:00+24:00",
            "not a timestamp",
        ] {
            assert_eq!(parse_rfc3339(input), None, "{input}");
        }
    }
}
